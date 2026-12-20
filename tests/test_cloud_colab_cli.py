"""Colab 官方 CLI 接入层（`pipeline/cloud_colab_cli.py`）单元测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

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

    # 拆开验证 _is_rsa_key_file 的两个独立判定分支（单删任一分支本测试必红）：
    # (a) 自定义文件名但 .pub 内容以 ssh-rsa 开头 -> 拒绝
    rsa_pub_only = tmp_path / "custom_colab_key"
    rsa_pub_only.write_text("PRIVATE\n", encoding="utf-8")
    (tmp_path / "custom_colab_key.pub").write_text("ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQtest user@host\n", encoding="utf-8")
    with pytest.raises(ValueError, match="拒绝 RSA 密钥"):
        cli.resolve_ssh_identity(str(rsa_pub_only))

    # (b) 文件名为 id_rsa 且无对应 .pub 文件 -> 同样拒绝
    rsa_name_only = tmp_path / "id_rsa"
    rsa_name_only.write_text("PRIVATE\n", encoding="utf-8")
    with pytest.raises(ValueError, match="拒绝 RSA 密钥"):
        cli.resolve_ssh_identity(str(rsa_name_only))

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


def test_bootstrap_script_and_kernel_watcher_contents(tmp_path: Path):
    # P0-1 回归：真实 bash 执行冷启动 clone（目标目录尚不存在）与二次幂等更新，绝不能提前建 data/ 阻断 git clone
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin), str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("hi\n", encoding="utf-8")
    for cmd in (
        ["config", "user.email", "t@t"],
        ["config", "user.name", "t"],
        ["checkout", "-b", "main"],
        ["add", "."],
        ["commit", "-m", "init"],
        ["push", "origin", "main"],
    ):
        subprocess.run(["git", "-C", str(seed), *cmd], check=True, capture_output=True)

    vm_root = tmp_path / "vm" / "anime-video-agent"
    vm_models = tmp_path / "vm" / "models"
    vm_logs = tmp_path / "vm" / "logs"
    script = cli.build_colab_remote_bootstrap_script(
        repo_url=str(origin),
        remote_root=str(vm_root),
        remote_models=str(vm_models),
        remote_log_dir=str(vm_logs),
        remote_python=str(tmp_path / "vm" / "venv" / "bin" / "python"),
        drive_cache_dir="/content/drive/MyDrive/ava_cache",
        use_drive_cache=False,
    )
    assert "ensure_colab_venv" in script
    assert "qwen-tts" not in script  # 装包清单单一真源归 tools/colab_worker.py，不得在脚本里二次硬编码
    assert "tmux" in script

    sh_part = script.split("python3 - <<'AVA_PY_BOOT'")[0]
    r_cold = subprocess.run(["bash", "-c", sh_part], capture_output=True, text=True)
    assert r_cold.returncode == 0, f"冷启动 git clone 失败: {r_cold.stderr}"
    for sub in ("library", "episodes", "voice", "cloud"):
        assert (vm_root / "data" / sub).is_dir()
    assert vm_models.is_dir() and vm_logs.is_dir() and (vm_root / "README.md").is_file()

    # 二次执行幂等更新同样成功且保留 data/ 骨架
    r_warm = subprocess.run(["bash", "-c", sh_part], capture_output=True, text=True)
    assert r_warm.returncode == 0, f"二次幂等更新失败: {r_warm.stderr}"

    watcher = cli.build_kernel_unassign_watcher_code("/content/.ava_unassign")
    assert "/content/.ava_unassign" in watcher
    assert "runtime.unassign()" in watcher


def test_try_mount_drive_noninteractive_aborts_immediately_on_unbuffered_prompt_and_closes_fd(tmp_path: Path, monkeypatch):
    # P0-8 回归：不带换行符的交互提示绝不能在 readline() 上死锁，必须立即命中并关闭 stdout FD
    class FakeProc:
        def __init__(self, payload: bytes):
            self.r_fd, self.w_fd = os.pipe()
            os.write(self.w_fd, payload)
            self.stdout = os.fdopen(self.r_fd, "rb", buffering=0)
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

    fake_auth = FakeProc(b"Press Enter after you have granted access:")
    monkeypatch.setattr(cli.subprocess, "Popen", lambda *a, **k: fake_auth)
    mounted, reason = cli.try_mount_drive_noninteractive(
        "ava-default",
        sessions_file=tmp_path / "colab_cli_sessions.json",
        cli_cmd=["/usr/bin/colab"],
        timeout_s=5,
    )
    assert mounted is False
    assert reason == "drive_auth_required"
    assert fake_auth.terminated is True
    assert fake_auth.stdout.closed is True

    # 超时场景：输出无换行普通文本且子进程不退，必须在 deadline 准时中止（不能永久阻塞）
    fake_hang = FakeProc(b"Mounting Google Drive...")
    monkeypatch.setattr(cli.subprocess, "Popen", lambda *a, **k: fake_hang)
    ticks = iter([0.0, 0.1, 6.0, 6.1])
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(ticks, 10.0))
    mounted2, reason2 = cli.try_mount_drive_noninteractive(
        "ava-default",
        sessions_file=tmp_path / "colab_cli_sessions.json",
        cli_cmd=["/usr/bin/colab"],
        timeout_s=5,
    )
    assert mounted2 is False
    assert "超时" in reason2
    assert fake_hang.terminated is True
    assert fake_hang.stdout.closed is True


def test_stop_not_found_and_proxy_guard_stale_zero_assignments_clean_store(tmp_path: Path, monkeypatch):
    # P1-2 回归：colab stop 返回 not found 或 usage 显示 Active assignments=0 时清理脏记录并阻断建机
    sf = tmp_path / "colab_cli_sessions.json"
    sf.write_text(
        json.dumps({"ava-default": {"endpoint": "m-s-stale", "url": "https://x.colab.google"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", "Error: Session 'ava-default' not found"),
    )
    ok, _ = cli.stop_colab_runtime("ava-default", sessions_file=sf, cli_cmd=["/usr/bin/colab"])
    assert ok is True
    assert cli.session_exists_in_store(sf, "ava-default") is False

    # 远端 watchdog 释放后 sessions.json 仍留脏条目，但 usage 报 Active assignments=0：
    # (a) 刚写入 (< STALE_USAGE_GRACE_S) 的新会话受宽限期保护，不得被瞬态 usage==0 删库阻断
    sf.write_text(
        json.dumps({"ava-default": {"endpoint": "m-s-fresh", "url": "https://x.colab.google"}}),
        encoding="utf-8",
    )
    called_fresh: list[list[str]] = []
    monkeypatch.setattr(cli, "require_colab_cli_command", lambda explicit_bin=None: ["/usr/bin/colab"])
    monkeypatch.setattr(cli, "query_colab_usage", lambda **kw: {"balance_cu": 50.0, "active_assignments": 0})
    rc_fresh = cli.run_proxy_guard(
        sf,
        "ava-default",
        runner=lambda cmd: called_fresh.append(cmd) or 0,
        check_live_usage=True,
    )
    assert rc_fresh == 0 and len(called_fresh) == 1
    assert cli.session_exists_in_store(sf, "ava-default") is True

    # (b) 超过宽限期的过期记录 -> proxy guard 清理并返 2，不调用 runner
    old_ts = os.path.getmtime(sf) - (cli.STALE_USAGE_GRACE_S + 30)
    os.utime(sf, (old_ts, old_ts))
    called: list[list[str]] = []
    rc = cli.run_proxy_guard(
        sf,
        "ava-default",
        runner=lambda cmd: called.append(cmd) or 0,
        check_live_usage=True,
    )
    assert rc == 2
    assert called == []
    assert cli.session_exists_in_store(sf, "ava-default") is False

    # (c) force_call=True：即使本地 sessions.json 已被清空，也必须真实调用 colab stop
    stop_cmds: list[list[str]] = []
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda cmd, **k: stop_cmds.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, "stopped", ""),
    )
    ok_force, _ = cli.stop_colab_runtime(
        "ava-default", sessions_file=sf, cli_cmd=["/usr/bin/colab"], force_call=True
    )
    assert ok_force is True and len(stop_cmds) == 1 and "stop" in stop_cmds[0]

    # (d) 非 TTY 下调用交互登录/Drive 授权立即给出明确指引，不挂死
    class FakeNonTTY:
        def isatty(self):
            return False

    monkeypatch.setattr(cli.sys, "stdin", FakeNonTTY())
    with pytest.raises(RuntimeError, match="非交互终端"):
        cli.interactive_cli_login(sessions_file=sf, cli_cmd=["/usr/bin/colab"])
    with pytest.raises(RuntimeError, match="非交互终端"):
        cli.interactive_drive_mount("ava-default", sessions_file=sf, cli_cmd=["/usr/bin/colab"])


def test_colab_cli_subprocess_handles_non_utf8_bytes_without_crash(tmp_path: Path):
    """D184 防回归：远端/CLI 输出含非法 UTF-8 字节流时，真实子进程必须安全解码而不抛 UnicodeDecodeError。"""
    import sys

    sf = tmp_path / "sessions.json"
    fake_cli = tmp_path / "fake_colab.py"
    fake_cli.write_text(
        "import sys\n"
        "sys.stdout.buffer.write(b'Signed in as: dev@example.com \\xff\\xfe\\n')\n"
        "sys.stdout.buffer.flush()\n",
        encoding="utf-8",
    )
    ok, label, info = cli.check_auth_status(
        sessions_file=sf,
        cli_cmd=[sys.executable, str(fake_cli)],
    )
    assert ok is True
    assert label == "dev@example.com"
    assert info is not None and info.get("email") == "dev@example.com"
