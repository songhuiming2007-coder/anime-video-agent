"""Colab 官方 CLI 接入层（`pipeline/cloud_colab_cli.py`）单元测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from pipeline import cloud_colab_cli as cli


def test_normalize_colab_gpu_and_session_name():
    assert cli.normalize_colab_gpu(None) == "T4"
    assert cli.normalize_colab_gpu("l4") == "L4"
    assert cli.normalize_colab_gpu("a100") == "A100"
    assert cli.normalize_colab_gpu("H100") == "H100"
    with pytest.raises(ValueError, match="不支持的 Colab GPU"):
        cli.normalize_colab_gpu("V100")

    assert cli.colab_session_name_for_slot("default") == "ava-default"
    assert cli.colab_session_name_for_slot("tts") == "ava-tts"
    assert cli.colab_session_name_for_slot("GPU_2") == "ava-GPU_2"
    with pytest.raises(ValueError, match="非法 Colab 会话槽位名"):
        cli.colab_session_name_for_slot("../bad")


def test_resolve_colab_cli_command_prefers_explicit_then_env_then_path(tmp_path: Path, monkeypatch):
    fake_bin = tmp_path / "colab"
    fake_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    # 1. 显式路径优先
    assert cli.resolve_colab_cli_command(explicit_bin=str(fake_bin)) == [str(fake_bin)]

    # 2. 环境变量优先于 PATH
    assert (
        cli.resolve_colab_cli_command(
            env={"AVA_COLAB_CLI_BIN": str(fake_bin)},
            which=lambda name: "/usr/bin/other-colab",
        )
        == [str(fake_bin)]
    )

    # 3. ~/.local/bin/colab 自动发现（解决 Electron 进程 PATH 缺少 ~/.local/bin 的问题）
    fake_home = tmp_path / "home"
    local_colab = fake_home / ".local" / "bin" / "colab"
    local_colab.parent.mkdir(parents=True)
    local_colab.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    local_colab.chmod(0o755)
    assert (
        cli.resolve_colab_cli_command(
            env={},
            which=lambda name: None,
            home=fake_home,
            allow_python_module=False,
        )
        == [str(local_colab)]
    )

    # 4. 全部找不到时返回 None，require_colab_cli_command 给出用户级 uv tool install 指引
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    monkeypatch.setattr(cli.importlib.util, "find_spec", lambda name: None)
    assert (
        cli.resolve_colab_cli_command(
            env={},
            which=lambda name: None,
            home=empty_home,
            allow_python_module=False,
        )
        is None
    )
    with pytest.raises(RuntimeError, match="uv tool install google-colab-cli"):
        cli.require_colab_cli_command(env={}, which=lambda name: None, home=empty_home)


def test_resolve_ssh_identity_accepts_ed25519_and_rejects_rsa(tmp_path: Path):
    ed = tmp_path / "id_ed25519"
    ed.write_text("PRIVATE\n", encoding="utf-8")
    (tmp_path / "id_ed25519.pub").write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest user@host\n", encoding="utf-8")
    assert cli.resolve_ssh_identity(str(ed)) == ed

    rsa = tmp_path / "id_rsa"
    rsa.write_text("PRIVATE\n", encoding="utf-8")
    (tmp_path / "id_rsa.pub").write_text("ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQtest user@host\n", encoding="utf-8")
    with pytest.raises(ValueError, match="拒绝 RSA 密钥"):
        cli.resolve_ssh_identity(str(rsa))

    with pytest.raises(ValueError, match="指定的 SSH 私钥不存在"):
        cli.resolve_ssh_identity(str(tmp_path / "nonexistent_key"))


def test_session_exists_in_store_validates_endpoint_and_url(tmp_path: Path):
    sf = tmp_path / "colab_cli_sessions.json"
    assert cli.session_exists_in_store(sf, "ava-default") is False

    # 上游 google-colab-cli SessionStore schema：{name: {endpoint, url, ...}}
    sf.write_text(
        json.dumps({"ava-default": {"endpoint": "m-s-abc", "url": "https://colab.example"}}),
        encoding="utf-8",
    )
    assert cli.session_exists_in_store(sf, "ava-default") is True
    assert cli.session_exists_in_store(sf, "ava-tts") is False

    # 缺 url 或 endpoint 视为无效会话
    sf.write_text(json.dumps({"ava-default": {"endpoint": "m-s-abc", "url": ""}}), encoding="utf-8")
    assert cli.session_exists_in_store(sf, "ava-default") is False

    # 损坏 JSON 返回 False，不抛异常
    sf.write_text("{broken json", encoding="utf-8")
    assert cli.session_exists_in_store(sf, "ava-default") is False


def test_proxy_guard_blocks_missing_session_without_spawning_colab(tmp_path: Path, capsys):
    """关键防幽灵 VM 守卫：sessions.json 无目标会话时必须在调用上游 colab ssh --proxy-mode 之前退出。"""
    sf = tmp_path / "colab_cli_sessions.json"
    sf.write_text("{}", encoding="utf-8")
    fake_cli = tmp_path / "colab"
    fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_cli.chmod(0o755)

    called: list[list[str]] = []
    rc = cli.run_proxy_guard(
        sf,
        "ava-default",
        cli_bin=str(fake_cli),
        runner=lambda argv: called.append(argv) or 0,
    )
    assert rc == 2
    assert called == [], "会话不存在时绝不能拉起 colab ssh --proxy-mode（上游会自动创建新计费 VM）"
    err = capsys.readouterr().err
    assert "ava-default" in err and "拦截自动建机" in err


def test_proxy_guard_delegates_when_session_present(tmp_path: Path):
    sf = tmp_path / "colab_cli_sessions.json"
    sf.write_text(
        json.dumps({"ava-tts": {"endpoint": "m-s-xyz", "url": "https://colab.example"}}),
        encoding="utf-8",
    )
    fake_cli = tmp_path / "colab"
    fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_cli.chmod(0o755)
    key = tmp_path / "id_ed25519"
    key.write_text("KEY\n", encoding="utf-8")

    launched: list[list[str]] = []
    rc = cli.run_proxy_guard(
        sf,
        "ava-tts",
        identity=str(key),
        cli_bin=str(fake_cli),
        runner=lambda argv: launched.append(argv) or 0,
    )
    assert rc == 0
    assert len(launched) == 1
    argv = launched[0]
    assert argv[0] == str(fake_cli)
    assert "--config" in argv and str(sf) in argv
    assert "--proxy-mode" in argv and "ava-tts" in argv and "-i" in argv and str(key) in argv


def test_build_colab_proxy_command_uses_guard_module(tmp_path: Path):
    sf = tmp_path / "colab_cli_sessions.json"
    cmd = cli.build_colab_proxy_command(
        "ava-default",
        sf,
        identity=Path("/Users/demo/.ssh/id_ed25519"),
        cli_bin="/Users/demo/.local/bin/colab",
        python_exe="/venv/bin/python",
    )
    assert "-m pipeline.cloud_colab_cli proxy" in cmd
    assert f"--config {sf}" in cmd
    assert "--session ava-default" in cmd
    assert "--identity /Users/demo/.ssh/id_ed25519" in cmd
    assert "--cli-bin /Users/demo/.local/bin/colab" in cmd


def test_parse_colab_usage_and_whoami_and_auth_detectors():
    usage_txt = """
    Current balance: 84.25 compute units
    Usage rate: 1.96 / hr
    Active assignments: 1
    """
    parsed = cli.parse_colab_usage(usage_txt)
    assert parsed is not None
    assert parsed["balance_cu"] == pytest.approx(84.25)
    assert parsed["rate_cu_per_hr"] == pytest.approx(1.96)
    assert parsed["active_assignments"] == 1

    who = cli.parse_colab_whoami("Logged in as: user@example.com (auth: google)\n")
    assert who == {"email": "user@example.com", "provider": "google"}
    assert cli.parse_colab_whoami("not authenticated") is None

    assert cli.output_requests_auth("Go to the following link in your browser:") is True
    assert cli.output_requests_auth("Allocated runtime m-s-123") is False
    assert cli.output_requests_drive_auth("REQUIRED: Google Drive Authorization needed") is True
    assert cli.output_requests_drive_auth("Mounted at /content/drive") is False


def test_bootstrap_script_and_kernel_watcher_contents():
    script = cli.build_colab_remote_bootstrap_script(
        remote_root="/content/anime-video-agent",
        remote_models="/content/models",
        remote_log_dir="/content/logs",
        drive_cache_dir="/content/drive/MyDrive/ava_cache",
    )
    assert "data/library" in script and "data/episodes" in script and "data/voice" in script
    assert "restore_colab_venv_cache" in script and "publish_colab_venv_cache" in script
    assert "'uv', 'venv', '--system-site-packages'" in script
    assert "tmux" in script

    watcher = cli.build_kernel_unassign_watcher_code("/content/.ava_unassign")
    assert "/content/.ava_unassign" in watcher
    assert "runtime.unassign()" in watcher


def test_try_mount_drive_noninteractive_aborts_immediately_on_auth_prompt(tmp_path: Path, monkeypatch):
    class FakeProc:
        def __init__(self):
            self.r_fd, self.w_fd = os.pipe()
            os.write(self.w_fd, b"REQUIRED: Google Drive Authorization needed\n")
            self.stdout = os.fdopen(self.r_fd, "r", encoding="utf-8")
            self.terminated = False
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True
            self.returncode = -15
            try:
                os.close(self.w_fd)
            except OSError:
                pass

        def kill(self):
            self.terminate()

        def wait(self, timeout=None):
            return self.returncode

    fake = FakeProc()
    monkeypatch.setattr(cli.subprocess, "Popen", lambda *a, **k: fake)

    mounted, reason = cli.try_mount_drive_noninteractive(
        "ava-default",
        sessions_file=tmp_path / "colab_cli_sessions.json",
        cli_cmd=["/usr/bin/colab"],
        timeout_s=5,
    )
    assert mounted is False
    assert reason == "drive_auth_required"
    assert fake.terminated is True
