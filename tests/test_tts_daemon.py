"""`pipeline/tts_daemon.py` 与 `pipeline/tts.py` 短保活推理守护进程单测（Perf v2 P4）。

严守 AGENTS.md §三：绝不 mock 真实模型或 ffmpeg；在可注入回调边界测完整 Unix Domain Socket
协议、UID/权限安全校验、缓存键五维敏感度、先释旧权再载新权、空闲自动退休、异常隔离、
客户端连接失败回退直跑、`voice.daemon_idle_s = 0` 禁用与 `--daemon-status` / `--daemon-stop` CLI。
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from pipeline import paths
from pipeline import tts
from pipeline import tts_daemon as td


@pytest.fixture
def short_sock_dir():
    """在 /tmp 下建极短临时目录，规避 macOS AF_UNIX 104 字节路径上限。"""
    d = Path(tempfile.mkdtemp(prefix="ava-td-", dir="/tmp"))
    os.chmod(d, 0o700)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _make_cfg(
    root: Path,
    *,
    engine: str = "qwen3_tts",
    model: str = "mlx-community/Qwen3-TTS-12Hz-1.7B-Base-bf16",
    ref_name: str = "ref.wav",
    ref_bytes: bytes = b"RIFF0000WAVEfmt ",
    extra: dict | None = None,
) -> dict:
    ref_path = root / ref_name
    if not ref_path.exists():
        ref_path.parent.mkdir(parents=True, exist_ok=True)
        ref_path.write_bytes(ref_bytes)
    cfg = {
        "engine": engine,
        "model": model,
        "ref_audio": ref_name,
        "lang_code": "zh",
        "seed_offset": 7,
    }
    if extra:
        cfg.update(extra)
    return cfg


def _start_thread_server(
    dp: td.DaemonPaths,
    *,
    idle_s: float = 5.0,
    repo_root: Path,
    loader,
    synthesizer,
    release_fn=None,
) -> tuple[td.TTSDaemonServer, threading.Thread]:
    kwargs: dict = {
        "idle_s": idle_s,
        "repo_root": repo_root,
        "loader": loader,
        "synthesizer": synthesizer,
    }
    if release_fn is not None:
        kwargs["release_fn"] = release_fn
    srv = td.TTSDaemonServer(dp, **kwargs)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    assert srv.wait_ready(timeout=3.0), "守护线程未在 3 秒内就绪"
    return srv, th


# ---------------------------------------------------------------------------
# 1. Socket 路径 UID + 仓库哈希隔离与安全权限校验
# ---------------------------------------------------------------------------


class TestSocketIsolationAndSecurity:
    def test_socket_path_uid_and_repo_hash_isolation(self, tmp_path: Path):
        repo_a = tmp_path / "repo-a"
        repo_b = tmp_path / "repo-b"
        repo_a.mkdir()
        repo_b.mkdir()

        dp_a1 = td.daemon_paths(repo_root=repo_a, uid=501)
        dp_a2 = td.daemon_paths(repo_root=repo_a, uid=501)
        dp_other_uid = td.daemon_paths(repo_root=repo_a, uid=502)
        dp_other_repo = td.daemon_paths(repo_root=repo_b, uid=501)

        assert dp_a1 == dp_a2
        assert dp_a1.sock_path.parent == Path("/tmp")
        assert dp_a1.sock_path.name.startswith("ava-tts-501-")
        assert dp_a1.sock_path.name.endswith(".sock")
        assert dp_other_uid.sock_path.name.startswith("ava-tts-502-")
        assert dp_a1.sock_path != dp_other_uid.sock_path
        assert dp_a1.sock_path != dp_other_repo.sock_path
        assert dp_a1.pid_path.name.endswith(".pid")
        assert dp_a1.meta_path.name.endswith(".meta.json")

    def test_validate_socket_parent_rejects_world_writable_without_sticky(self, tmp_path: Path):
        unsafe_dir = tmp_path / "world_writable"
        unsafe_dir.mkdir()
        os.chmod(unsafe_dir, 0o777)
        try:
            with pytest.raises(td.DaemonSecurityError, match="sticky"):
                td.validate_socket_parent(unsafe_dir / "s.sock")
        finally:
            os.chmod(unsafe_dir, 0o700)

    def test_validate_socket_parent_rejects_symlink_target(self, short_sock_dir: Path):
        real_target = short_sock_dir / "real"
        real_target.write_text("x", encoding="utf-8")
        link = short_sock_dir / "evil.sock"
        link.symlink_to(real_target)
        with pytest.raises(td.DaemonSecurityError, match="符号链接"):
            td.validate_socket_parent(link)

    def test_validate_socket_file_enforces_0600_and_socket_type(self, short_sock_dir: Path):
        reg = short_sock_dir / "not-a-sock.sock"
        reg.write_text("x", encoding="utf-8")
        os.chmod(reg, 0o600)
        with pytest.raises(td.DaemonSecurityError, match="不是 Unix socket"):
            td.validate_socket_file(reg)

        sock_path = short_sock_dir / "wide.sock"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.bind(str(sock_path))
            os.chmod(sock_path, 0o644)
            with pytest.raises(td.DaemonSecurityError, match="权限过宽"):
                td.validate_socket_file(sock_path)
            os.chmod(sock_path, 0o600)
            td.validate_socket_file(sock_path)
        finally:
            s.close()
            sock_path.unlink(missing_ok=True)

    def test_server_binds_socket_pid_meta_with_0600(self, tmp_path: Path, short_sock_dir: Path):
        dp = td.daemon_paths(repo_root=tmp_path, base_dir=short_sock_dir)
        srv, th = _start_thread_server(
            dp,
            idle_s=5.0,
            repo_root=tmp_path,
            loader=lambda cfg: {"cfg": cfg},
            synthesizer=lambda eng, txt, dest, att, seed, emo, voice: 24000,
        )
        try:
            for p in (dp.sock_path, dp.pid_path, dp.meta_path):
                assert p.exists(), f"{p} 应已创建"
                assert stat.S_IMODE(os.lstat(p).st_mode) == 0o600
        finally:
            srv.request_stop()
            th.join(timeout=3.0)


# ---------------------------------------------------------------------------
# 2. 缓存键五维敏感度与「先释旧权再载新权」
# ---------------------------------------------------------------------------


class TestModelCacheKeyAndRelease:
    def test_cache_key_sensitive_to_all_five_dimensions_and_ignores_035_edits(self, tmp_path: Path):
        local_model_a = tmp_path / "models" / "m_a"
        local_model_b = tmp_path / "models" / "m_b"
        local_model_a.mkdir(parents=True)
        local_model_b.mkdir(parents=True)

        cfg_base = _make_cfg(tmp_path, engine="qwen3_tts", model="models/m_a", ref_name="a.wav")
        k_base = td.build_model_cache_key(cfg_base, repo_root=tmp_path)

        # 03.5 连续修音只改 readings / pinyin_injections / segment_seeds / seed_offset / overlay：必须命中同一键
        cfg_same = {
            **cfg_base,
            "seed_offset": 99,
            "segment_seeds": {"12": 4242},
            "readings": {"喰种": "餐种"},
            "pinyin_injections": {"世界": "shi4 jie4"},
            "overlay": {"injections": {"*": {"台前": "tai2 qian2"}}},
        }
        assert td.build_model_cache_key(cfg_same, repo_root=tmp_path) == k_base

        # 维 1：engine 变化
        k_engine = td.build_model_cache_key({**cfg_base, "engine": "indextts"}, repo_root=tmp_path)
        assert k_engine != k_base
        assert k_engine.engine == "indextts"

        # 维 2：resolved_model_dir 变化（本地目录间切换 & 本地→HF ID）
        k_model_b = td.build_model_cache_key({**cfg_base, "model": "models/m_b"}, repo_root=tmp_path)
        k_model_hf = td.build_model_cache_key(
            {**cfg_base, "model": "mlx-community/other-model"}, repo_root=tmp_path
        )
        assert k_model_b != k_base
        assert k_model_hf != k_base

        # 维 3：ref_audio_path 变化
        (tmp_path / "b.wav").write_bytes((tmp_path / "a.wav").read_bytes())
        k_ref_path = td.build_model_cache_key({**cfg_base, "ref_audio": "b.wav"}, repo_root=tmp_path)
        assert k_ref_path != k_base

        # 维 4：ref_audio_mtime_ns 变化（同字节长度，推进 mtime_ns）
        ref_a = tmp_path / "a.wav"
        st_before = ref_a.stat()
        ref_a.write_bytes(b"RIFF1111WAVEfmt ")  # 严格同长度 16 字节
        os.utime(ref_a, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 5_000_000))
        k_mtime = td.build_model_cache_key(cfg_base, repo_root=tmp_path)
        assert k_mtime.ref_audio_size == k_base.ref_audio_size
        assert k_mtime.ref_audio_mtime_ns != k_base.ref_audio_mtime_ns
        assert k_mtime != k_base

        # 维 5：ref_audio_size 变化（锁回原 mtime_ns，仅改大小）
        ref_a.write_bytes(b"RIFF1111WAVEfmt EXTRA")
        os.utime(ref_a, ns=(st_before.st_atime_ns, k_mtime.ref_audio_mtime_ns))
        k_size = td.build_model_cache_key(cfg_base, repo_root=tmp_path)
        assert k_size.ref_audio_mtime_ns == k_mtime.ref_audio_mtime_ns
        assert k_size.ref_audio_size != k_mtime.ref_audio_size
        assert k_size != k_mtime

    def test_switch_model_releases_old_before_loading_new(self, tmp_path: Path, short_sock_dir: Path):
        events: list[str] = []
        active_engines: list[str] = []

        def fake_loader(cfg: dict) -> dict:
            # 严禁双倍常驻内存：新权重开始加载时，旧权重必须已经完成释放
            assert active_engines == [], f"载入新模型前旧模型未释放：{active_engines}"
            tag = f"{cfg['engine']}:{cfg['ref_audio']}"
            events.append(f"load:{tag}")
            active_engines.append(tag)
            return {"tag": tag}

        def fake_release(eng: object) -> None:
            tag = eng["tag"]  # type: ignore[index]
            events.append(f"release:{tag}")
            active_engines.remove(tag)

        def fake_synth(eng, text, dest: Path, attempt, seed, emo, voice) -> int:
            dest.write_bytes(f"{eng['tag']}|{text}|{seed}".encode("utf-8"))
            return 24000

        cfg1 = _make_cfg(tmp_path, engine="qwen3_tts", ref_name="r1.wav")
        cfg2 = _make_cfg(tmp_path, engine="indextts", ref_name="r2.wav")
        dp = td.daemon_paths(repo_root=tmp_path, base_dir=short_sock_dir)

        srv, th = _start_thread_server(
            dp,
            idle_s=5.0,
            repo_root=tmp_path,
            loader=fake_loader,
            synthesizer=fake_synth,
            release_fn=fake_release,
        )
        try:
            out1 = tmp_path / "s1.wav"
            r1 = td.send_request(dp.sock_path, {
                "op": "synthesize", "cfg": cfg1, "text": "第一句", "dest": str(out1),
                "attempt": 1, "seed": 7, "emo_params": None, "voice": None,
            })
            assert r1 == {"ok": True, "sample_rate": 24000, "cache_hit": False}

            # 同键第二次请求：命中缓存，不重加载也不释放
            out2 = tmp_path / "s2.wav"
            r2 = td.send_request(dp.sock_path, {
                "op": "synthesize", "cfg": cfg1, "text": "第二句", "dest": str(out2),
                "attempt": 1, "seed": 8, "emo_params": None, "voice": None,
            })
            assert r2 == {"ok": True, "sample_rate": 24000, "cache_hit": True}

            # 切换引擎/参考音：必须先 release 旧模型，再 load 新模型
            out3 = tmp_path / "s3.wav"
            r3 = td.send_request(dp.sock_path, {
                "op": "synthesize", "cfg": cfg2, "text": "第三句", "dest": str(out3),
                "attempt": 1, "seed": 9, "emo_params": None, "voice": None,
            })
            assert r3 == {"ok": True, "sample_rate": 24000, "cache_hit": False}
            assert events == [
                "load:qwen3_tts:r1.wav",
                "release:qwen3_tts:r1.wav",
                "load:indextts:r2.wav",
            ]
        finally:
            srv.request_stop()
            th.join(timeout=3.0)

        # 退出时自动释放最后一份权重
        assert events[-1] == "release:indextts:r2.wav"
        assert active_engines == []

    def test_release_engine_memory_clears_heavy_attrs(self):
        class DummyEngine:
            def __init__(self):
                self.model = object()
                self._mlx_spk_embed = object()
                self._voice_profiles = {"a": object()}

        eng = DummyEngine()
        td.release_engine_memory(eng)
        assert eng.model is None
        assert eng._mlx_spk_embed is None
        assert eng._voice_profiles is None


# ---------------------------------------------------------------------------
# 3. 空闲自动退休、串行化与单请求异常隔离
# ---------------------------------------------------------------------------


class TestIdleExitSerializationAndFaultIsolation:
    def test_idle_timeout_auto_exits_and_cleans_socket_pid_meta(self, tmp_path: Path, short_sock_dir: Path):
        released: list[object] = []
        cfg = _make_cfg(tmp_path)
        dp = td.daemon_paths(repo_root=tmp_path, base_dir=short_sock_dir)
        srv, th = _start_thread_server(
            dp,
            idle_s=0.25,
            repo_root=tmp_path,
            loader=lambda c: {"m": 1},
            synthesizer=lambda eng, txt, dest, att, seed, emo, voice: (dest.write_bytes(b"ok"), 24000)[1],
            release_fn=lambda e: released.append(e),
        )
        out = tmp_path / "idle.wav"
        resp = td.send_request(dp.sock_path, {
            "op": "synthesize", "cfg": cfg, "text": "测试", "dest": str(out),
            "attempt": 1, "seed": 1, "emo_params": None, "voice": None,
        })
        assert resp["ok"] is True

        # 查 status 不应无限续期导致不退出
        st = td.send_request(dp.sock_path, {"op": "status"})
        assert st["ok"] is True
        assert st["loaded"]["engine"] == "qwen3_tts"

        th.join(timeout=3.0)
        assert not th.is_alive(), "守护应在 idle_s=0.25s 后自动退出"
        assert not dp.sock_path.exists(), "空闲退出后应清理 socket"
        assert not dp.pid_path.exists(), "空闲退出后应清理 pid"
        assert not dp.meta_path.exists(), "空闲退出后应清理 meta"
        assert len(released) == 1, "空闲退出前应显式释放常驻模型"

    def test_serializes_concurrent_requests_and_isolates_single_request_error(
        self, tmp_path: Path, short_sock_dir: Path
    ):
        cfg = _make_cfg(tmp_path)
        dp = td.daemon_paths(repo_root=tmp_path, base_dir=short_sock_dir)
        in_flight = 0
        max_in_flight = 0
        guard = threading.Lock()

        def fake_synth(eng, txt, dest: Path, att, seed, emo, voice) -> int:
            nonlocal in_flight, max_in_flight
            with guard:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
            try:
                if txt == "BOOM":
                    raise RuntimeError("合成单句失败")
                time.sleep(0.08)
                dest.write_bytes(txt.encode("utf-8"))
                return 24000
            finally:
                with guard:
                    in_flight -= 1

        srv, th = _start_thread_server(
            dp,
            idle_s=5.0,
            repo_root=tmp_path,
            loader=lambda c: {"ok": True},
            synthesizer=fake_synth,
            release_fn=lambda e: None,
        )
        try:
            # 1) 单请求抛异常：回传 ok=False，但守护不崩，下一条照常命中缓存成功
            bad = td.send_request(dp.sock_path, {
                "op": "synthesize", "cfg": cfg, "text": "BOOM", "dest": str(tmp_path / "bad.wav"),
                "attempt": 1, "seed": 1, "emo_params": None, "voice": None,
            })
            assert bad["ok"] is False
            assert bad["error_type"] == "RuntimeError"
            assert "合成单句失败" in bad["error"]

            # 2) 云端引擎请求直接被守护拒绝
            cloud_resp = td.send_request(dp.sock_path, {
                "op": "synthesize", "cfg": {**cfg, "engine": "qwen3_tts_cuda"},
                "text": "云端", "dest": str(tmp_path / "cloud.wav"),
                "attempt": 1, "seed": 1, "emo_params": None, "voice": None,
            })
            assert cloud_resp["ok"] is False
            assert "本地 MLX" in cloud_resp["error"]

            # 3) 并发 3 条请求：严格串行，max_in_flight == 1
            results: list[dict] = []
            errs: list[Exception] = []

            def worker(i: int) -> None:
                try:
                    r = td.send_request(dp.sock_path, {
                        "op": "synthesize", "cfg": cfg, "text": f"句{i}",
                        "dest": str(tmp_path / f"c{i}.wav"),
                        "attempt": 1, "seed": i, "emo_params": None, "voice": None,
                    })
                    results.append(r)
                except Exception as ex:  # noqa: BLE001
                    errs.append(ex)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
            for t_w in threads:
                t_w.start()
            for t_w in threads:
                t_w.join(timeout=5.0)

            assert not errs
            assert len(results) == 3
            assert all(r["ok"] for r in results)
            assert max_in_flight == 1, f"并发请求必须严格串行，观测到并发度 {max_in_flight}"
        finally:
            srv.request_stop()
            th.join(timeout=3.0)


# ---------------------------------------------------------------------------
# 4. 客户端降级回退、云端跳过与 voice.daemon_idle_s = 0 禁用
# ---------------------------------------------------------------------------


class TestClientFallbackAndDisable:
    def test_cloud_engine_never_touches_daemon(self, tmp_path: Path, short_sock_dir: Path):
        cfg = _make_cfg(tmp_path, engine="qwen3_tts_cuda")
        spawn_called = False

        def fail_spawn(*a, **k):
            nonlocal spawn_called
            spawn_called = True
            raise AssertionError("云端引擎绝不应触发守护拉起")

        direct_sentinel = object()
        eng = td.create_engine_or_proxy(
            cfg,
            direct_factory=lambda c: direct_sentinel,
            repo_root=tmp_path,
            base_dir=short_sock_dir,
            spawn_fn=fail_spawn,
        )
        assert eng is direct_sentinel
        assert not spawn_called
        assert not td.is_local_mlx_engine(cfg)
        assert td.is_local_mlx_engine({**cfg, "engine": "qwen3_tts"})
        assert td.is_local_mlx_engine({**cfg, "engine": "indextts"})

    def test_daemon_idle_s_zero_disables_daemon(self, tmp_path: Path, short_sock_dir: Path, monkeypatch):
        cfg = _make_cfg(tmp_path, engine="qwen3_tts")
        monkeypatch.setattr(paths, "conf", lambda k, d=None: 0 if k == "voice.daemon_idle_s" else d)
        assert td.resolve_daemon_idle_s() == 0.0

        def fail_spawn(*a, **k):
            raise AssertionError("voice.daemon_idle_s=0 时绝不应拉起守护")

        direct_sentinel = object()
        eng = td.create_engine_or_proxy(
            cfg,
            direct_factory=lambda c: direct_sentinel,
            repo_root=tmp_path,
            base_dir=short_sock_dir,
            spawn_fn=fail_spawn,
        )
        assert eng is direct_sentinel

    def test_invalid_daemon_idle_s_rejected(self):
        for bad in (True, False, -1, float("nan"), float("inf"), "not-a-num"):
            with pytest.raises(ValueError):
                td.resolve_daemon_idle_s(bad)

    def test_spawn_failure_falls_back_to_direct_engine(
        self, tmp_path: Path, short_sock_dir: Path, capsys
    ):
        cfg = _make_cfg(tmp_path, engine="qwen3_tts")
        direct_calls: list[dict] = []

        class DirectEng:
            def __init__(self, c: dict):
                direct_calls.append(c)

            def synthesize(self, text, dest, attempt, seed, emo_params=None, voice=None):
                Path(dest).write_bytes(b"direct-wav")
                return 24000

        def broken_spawn(*a, **k):
            raise OSError("模拟守护启动失败")

        eng = td.create_engine_or_proxy(
            cfg,
            direct_factory=DirectEng,
            repo_root=tmp_path,
            idle_s=60.0,
            base_dir=short_sock_dir,
            spawn_fn=broken_spawn,
        )
        assert isinstance(eng, DirectEng)
        assert len(direct_calls) == 1
        err_text = capsys.readouterr().err
        assert "回退到本地进程直跑" in err_text

    def test_mid_run_daemon_exit_seamlessly_falls_back_to_direct(
        self, tmp_path: Path, short_sock_dir: Path, capsys
    ):
        cfg = _make_cfg(tmp_path, engine="qwen3_tts")
        dp = td.daemon_paths(repo_root=tmp_path, base_dir=short_sock_dir)
        daemon_hits: list[str] = []
        direct_hits: list[str] = []

        class DirectEng:
            def synthesize(self, text, dest: Path, attempt, seed, emo_params=None, voice=None):
                direct_hits.append(text)
                Path(dest).write_bytes(f"direct:{text}".encode("utf-8"))
                return 24000

        def fake_synth(eng, text, dest: Path, att, seed, emo, voice) -> int:
            daemon_hits.append(text)
            dest.write_bytes(f"daemon:{text}".encode("utf-8"))
            return 24000

        srv, th = _start_thread_server(
            dp,
            idle_s=5.0,
            repo_root=tmp_path,
            loader=lambda c: {"m": 1},
            synthesizer=fake_synth,
            release_fn=lambda e: None,
        )
        proxy = td.DaemonEngineProxy(
            cfg,
            direct_factory=lambda c: DirectEng(),
            dp=dp,
            idle_s=5.0,
            repo_root=tmp_path,
            base_dir=short_sock_dir,
            auto_start=False,
        )

        # 第一句走守护成功
        out1 = tmp_path / "p1.wav"
        rate1 = proxy.synthesize("第一句", out1, attempt=1, seed=7)
        assert rate1 == 24000
        assert out1.read_bytes() == "daemon:第一句".encode("utf-8")
        assert daemon_hits == ["第一句"]
        assert not proxy.fell_back

        # 守护中途停机退出
        srv.request_stop()
        th.join(timeout=3.0)
        assert not dp.sock_path.exists()

        # 第二句自动无缝回退本地直跑，不抛异常
        out2 = tmp_path / "p2.wav"
        rate2 = proxy.synthesize("第二句", out2, attempt=1, seed=8)
        assert rate2 == 24000
        assert out2.read_bytes() == "direct:第二句".encode("utf-8")
        assert direct_hits == ["第二句"]
        assert proxy.fell_back
        assert "回退到本地进程直跑" in capsys.readouterr().err

    def test_unsafe_socket_mode_refuses_connection_and_falls_back_without_spawning(
        self, tmp_path: Path, short_sock_dir: Path, capsys
    ):
        cfg = _make_cfg(tmp_path, engine="qwen3_tts")
        dp = td.daemon_paths(repo_root=tmp_path, base_dir=short_sock_dir)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(dp.sock_path))
        os.chmod(dp.sock_path, 0o644)
        try:
            class DirectEng:
                def synthesize(self, text, dest: Path, attempt, seed, emo_params=None, voice=None):
                    Path(dest).write_bytes(b"safe-direct")
                    return 24000

            proxy = td.DaemonEngineProxy(
                cfg,
                direct_factory=lambda c: DirectEng(),
                dp=dp,
                idle_s=5.0,
                repo_root=tmp_path,
                base_dir=short_sock_dir,
                auto_start=True,
                spawn_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError("权限异常 socket 不应拉起守护")),
            )
            out = tmp_path / "safe.wav"
            assert proxy.synthesize("安全回退", out, attempt=1, seed=1) == 24000
            assert out.read_bytes() == b"safe-direct"
            assert proxy.fell_back
            assert "权限过宽" in capsys.readouterr().err
        finally:
            s.close()
            dp.sock_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 5. CLI `--daemon-status` / `--daemon-stop` 与真实独立子进程生命周期
# ---------------------------------------------------------------------------


class TestDaemonCliAndSubprocessLifecycle:
    def test_cli_status_and_stop_against_running_daemon(
        self, tmp_path: Path, short_sock_dir: Path, monkeypatch, capsys
    ):
        cfg = _make_cfg(tmp_path)
        dp = td.daemon_paths(repo_root=tmp_path, base_dir=short_sock_dir)
        monkeypatch.setattr(paths, "ROOT", tmp_path)
        # 覆盖 daemon_paths 默认 base_dir，让 CLI 命中测试隔离目录
        orig_daemon_paths = td.daemon_paths
        monkeypatch.setattr(
            td,
            "daemon_paths",
            lambda repo_root=None, uid=None, base_dir=None: orig_daemon_paths(
                repo_root=repo_root or tmp_path,
                uid=uid,
                base_dir=base_dir or short_sock_dir,
            ),
        )

        # 未运行时：status 报告未运行，stop 报告无需停机
        assert tts.main(["--daemon-status"]) == 0
        assert "未运行" in capsys.readouterr().out
        assert tts.main(["--daemon-stop"]) == 0
        assert "未运行" in capsys.readouterr().out

        # 启动守护并合成一句，使 status 能展示已加载模型
        srv, th = _start_thread_server(
            dp,
            idle_s=30.0,
            repo_root=tmp_path,
            loader=lambda c: {"m": 1},
            synthesizer=lambda eng, txt, dest, att, seed, emo, voice: (dest.write_bytes(b"ok"), 24000)[1],
            release_fn=lambda e: None,
        )
        try:
            td.send_request(dp.sock_path, {
                "op": "synthesize", "cfg": cfg, "text": "一句", "dest": str(tmp_path / "x.wav"),
                "attempt": 1, "seed": 7, "emo_params": None, "voice": None,
            })

            assert tts.main(["--daemon-status"]) == 0
            out_status = capsys.readouterr().out
            assert "运行中" in out_status
            assert "qwen3_tts" in out_status
            assert "剩余保活" in out_status

            assert tts.main(["--daemon-stop"]) == 0
            out_stop = capsys.readouterr().out
            assert "已停止" in out_stop
            th.join(timeout=3.0)
            assert not th.is_alive()
            assert not dp.sock_path.exists()
            assert not dp.pid_path.exists()
        finally:
            srv.request_stop()
            th.join(timeout=2.0)

    def test_cli_mutual_exclusion_guards(self):
        with pytest.raises(SystemExit, match="互斥"):
            tts.main(["--daemon-status", "--daemon-stop"])
        with pytest.raises(SystemExit, match="不能与配音子命令同用"):
            tts.main(["--daemon-status", "run", "ep01"])

    def test_real_detached_subprocess_spawn_status_and_stop(self, tmp_path: Path, short_sock_dir: Path):
        """真实独立子进程冒烟：不触碰 MLX 模型，验证 `ensure_daemon_running` → `status` → `stop` 闭环。"""
        dp = td.daemon_paths(repo_root=tmp_path, base_dir=short_sock_dir)
        # 子进程需能从真实仓库根导入 pipeline.tts_daemon，同时用 --repo-root / --base-dir 隔离路径
        repo_code_root = Path(__file__).resolve().parent.parent

        def spawn_with_repo_pythonpath(
            dpaths: td.DaemonPaths,
            *,
            idle_s: float,
            repo_root: Path,
            base_dir: Path | None,
        ) -> subprocess.Popen:
            cmd = [
                sys.executable, "-m", "pipeline.tts_daemon", "serve",
                "--idle-s", str(idle_s),
                "--repo-root", str(repo_root),
                "--base-dir", str(base_dir),
            ]
            env = os.environ.copy()
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["PYTHONPATH"] = str(repo_code_root)
            return subprocess.Popen(
                cmd,
                cwd=str(repo_code_root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )

        st = td.ensure_daemon_running(
            dp,
            idle_s=15.0,
            repo_root=tmp_path,
            base_dir=short_sock_dir,
            spawn_fn=spawn_with_repo_pythonpath,
        )
        try:
            assert st["ok"] is True
            daemon_pid = st["pid"]
            assert isinstance(daemon_pid, int) and daemon_pid != os.getpid()
            assert stat.S_IMODE(os.lstat(dp.sock_path).st_mode) == 0o600

            info = td.daemon_status(repo_root=tmp_path, base_dir=short_sock_dir)
            assert info["running"] is True
            assert info["pid"] == daemon_pid
        finally:
            stop_info = td.daemon_stop(repo_root=tmp_path, base_dir=short_sock_dir)
        assert stop_info["stopped"] is True
        assert not dp.sock_path.exists()
        assert not dp.pid_path.exists()
        assert not dp.meta_path.exists()


# ---------------------------------------------------------------------------
# 6. 红队审查回归：P0-1 / P0-2 / P1-1 / P1-2 / P1-3 / P2-1 / P2-2
# ---------------------------------------------------------------------------


class TestRedTeamRegressions:
    def test_p0_1_busy_synth_does_not_block_status_or_trigger_double_spawn(
        self, tmp_path: Path, short_sock_dir: Path
    ):
        """P0-1：首句合成/冷载阻塞 > CONNECT_TIMEOUT_S（2.5s）期间：
        - daemon_status() 在 <0.5s 内返回 running=True, busy=True；
        - 第二路 ensure_daemon_running() 复连同一守护，spawn_fn 调用次数为 0；
        - 原 socket inode 不变。
        """
        cfg = _make_cfg(tmp_path)
        dp = td.daemon_paths(repo_root=tmp_path, base_dir=short_sock_dir)
        entered = threading.Event()
        release = threading.Event()

        def slow_synth(eng, txt, dest: Path, att, seed, emo, voice) -> int:
            entered.set()
            release.wait(timeout=5.0)
            dest.write_bytes(b"slow-done")
            return 24000

        srv, th = _start_thread_server(
            dp,
            idle_s=5.0,
            repo_root=tmp_path,
            loader=lambda c: {"m": 1},
            synthesizer=slow_synth,
            release_fn=lambda e: None,
        )
        orig_ino = os.lstat(dp.sock_path).st_ino
        synth_res: list[dict] = []
        synth_err: list[Exception] = []

        def run_slow():
            try:
                synth_res.append(
                    td.send_request(
                        dp.sock_path,
                        {
                            "op": "synthesize",
                            "cfg": cfg,
                            "text": "长句",
                            "dest": str(tmp_path / "slow.wav"),
                            "attempt": 1,
                            "seed": 7,
                            "emo_params": None,
                            "voice": None,
                        },
                        read_timeout_s=10.0,
                    )
                )
            except Exception as ex:  # noqa: BLE001
                synth_err.append(ex)

        client_th = threading.Thread(target=run_slow, daemon=True)
        client_th.start()
        try:
            assert entered.wait(timeout=2.0), "slow_synth 未进入执行"
            # 持续占用超过 CONNECT_TIMEOUT_S（2.0s），期间多次探测 status 与 ensure_daemon_running
            t_start = time.monotonic()
            info = td.daemon_status(repo_root=tmp_path, base_dir=short_sock_dir)
            elapsed_status = time.monotonic() - t_start
            assert elapsed_status < 0.5, f"status 响应耗时过长：{elapsed_status:.3f}s"
            assert info["running"] is True
            assert info["busy"] is True

            spawn_calls = 0

            def forbid_spawn(*a, **k):
                nonlocal spawn_calls
                spawn_calls += 1
                raise AssertionError("忙碌期间绝不允许拉起第二份守护")

            ensured = td.ensure_daemon_running(
                dp,
                idle_s=5.0,
                repo_root=tmp_path,
                base_dir=short_sock_dir,
                spawn_fn=forbid_spawn,
            )
            assert ensured["ok"] is True
            assert ensured["busy"] is True
            assert spawn_calls == 0

            # 保持阻塞超过 CONNECT_TIMEOUT_S 后再复检一次
            time.sleep(td.CONNECT_TIMEOUT_S + 0.3)
            t_start2 = time.monotonic()
            info2 = td.daemon_status(repo_root=tmp_path, base_dir=short_sock_dir)
            assert (time.monotonic() - t_start2) < 0.5
            assert info2["running"] is True
            assert info2["busy"] is True
            assert os.lstat(dp.sock_path).st_ino == orig_ino
        finally:
            release.set()
            client_th.join(timeout=5.0)
            srv.request_stop()
            th.join(timeout=3.0)

        assert not synth_err
        assert synth_res and synth_res[0]["ok"] is True
        assert (tmp_path / "slow.wav").read_bytes() == b"slow-done"

    def test_p0_2_concurrent_ensure_daemon_running_spawns_strictly_once(
        self, tmp_path: Path, short_sock_dir: Path
    ):
        """P0-2：6 路并发同时撞入 ensure_daemon_running，flock 严格保证 spawn_fn 只调用 1 次。"""
        dp = td.daemon_paths(repo_root=tmp_path, base_dir=short_sock_dir)
        spawn_count = 0
        count_lock = threading.Lock()
        servers: list[tuple[td.TTSDaemonServer, threading.Thread]] = []

        class _FakeProc:
            def poll(self):
                return None

        def delayed_thread_spawn(dpaths, *, idle_s, repo_root, base_dir):
            nonlocal spawn_count
            with count_lock:
                spawn_count += 1
            # 故意延时 0.15s：若无 flock 互斥，6 线程必同时冲进 spawner
            time.sleep(0.15)
            srv, th = _start_thread_server(
                dpaths,
                idle_s=idle_s,
                repo_root=repo_root,
                loader=lambda c: {"m": 1},
                synthesizer=lambda eng, txt, dest, att, seed, emo, voice: 24000,
                release_fn=lambda e: None,
            )
            servers.append((srv, th))
            return _FakeProc()

        n_workers = 6
        barrier = threading.Barrier(n_workers)
        results: list[dict] = []
        errors: list[Exception] = []

        def worker():
            try:
                barrier.wait(timeout=3.0)
                resp = td.ensure_daemon_running(
                    dp,
                    idle_s=10.0,
                    repo_root=tmp_path,
                    base_dir=short_sock_dir,
                    spawn_fn=delayed_thread_spawn,
                )
                results.append(resp)
            except Exception as ex:  # noqa: BLE001
                errors.append(ex)

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(n_workers)]
        for t_w in threads:
            t_w.start()
        for t_w in threads:
            t_w.join(timeout=8.0)

        try:
            assert not errors, f"并发启动出现异常：{errors}"
            assert len(results) == n_workers
            assert spawn_count == 1, f"spawn_fn 应严格只调用 1 次，实际 {spawn_count} 次"
            pids = {r["pid"] for r in results}
            assert len(pids) == 1
        finally:
            for srv, th in servers:
                srv.request_stop()
                th.join(timeout=3.0)

    def test_p0_2_stale_dead_socket_self_heals_and_security_error_propagates(
        self, tmp_path: Path, short_sock_dir: Path
    ):
        """P0-2：SIGKILL 遗留的死 .sock（真实 ConnectionRefusedError）+ 死 .pid 自动清理并拉起健康守护；
        权限异常（0o644）socket 在 _prepare_socket 中绝不被吞掉。
        """
        dp = td.daemon_paths(repo_root=tmp_path, base_dir=short_sock_dir)
        # 1) 造真实死 socket（bind 后 close 产生 ConnectionRefusedError）+ 不存在的 PID
        dead_s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead_s.bind(str(dp.sock_path))
        os.chmod(dp.sock_path, 0o600)
        dead_s.close()
        dp.pid_path.write_text("999999\n", encoding="utf-8")
        os.chmod(dp.pid_path, 0o600)

        servers: list[tuple[td.TTSDaemonServer, threading.Thread]] = []

        class _FakeProc:
            def poll(self):
                return None

        def spawn_healthy(dpaths, *, idle_s, repo_root, base_dir):
            # 进入 spawner 前，死 socket 必须已被清理干净
            assert not dpaths.sock_path.exists(), "死 socket 应在拉起新守护前被清理"
            srv, th = _start_thread_server(
                dpaths,
                idle_s=idle_s,
                repo_root=repo_root,
                loader=lambda c: {"m": 1},
                synthesizer=lambda eng, txt, dest, att, seed, emo, voice: 24000,
                release_fn=lambda e: None,
            )
            servers.append((srv, th))
            return _FakeProc()

        try:
            resp = td.ensure_daemon_running(
                dp,
                idle_s=10.0,
                repo_root=tmp_path,
                base_dir=short_sock_dir,
                spawn_fn=spawn_healthy,
            )
            assert resp["ok"] is True
        finally:
            for srv, th in servers:
                srv.request_stop()
                th.join(timeout=3.0)

        # 2) _prepare_socket 遇到权限过宽 socket 必须抛出 DaemonSecurityError（不得静默 unlink 吞掉）
        bad_s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        bad_s.bind(str(dp.sock_path))
        os.chmod(dp.sock_path, 0o644)
        bad_s.close()
        try:
            srv_bad = td.TTSDaemonServer(dp, idle_s=5.0, repo_root=tmp_path)
            with pytest.raises(td.DaemonSecurityError, match="权限过宽"):
                srv_bad._prepare_socket()
        finally:
            dp.sock_path.unlink(missing_ok=True)

    def test_p1_1_load_phase_error_propagates_without_fallback(
        self, tmp_path: Path, short_sock_dir: Path, capsys
    ):
        """P1-1：守护在线但 loader 报错（phase == 'load'）时直接抛异常，不降级直跑、不重复冷载。"""
        cfg = _make_cfg(tmp_path)
        dp = td.daemon_paths(repo_root=tmp_path, base_dir=short_sock_dir)
        direct_calls = 0

        def broken_loader(c: dict):
            raise RuntimeError("corrupted weights")

        def forbid_direct(c: dict):
            nonlocal direct_calls
            direct_calls += 1
            raise AssertionError("phase == load 报错不应降级调用 direct_factory")

        srv, th = _start_thread_server(
            dp,
            idle_s=5.0,
            repo_root=tmp_path,
            loader=broken_loader,
            synthesizer=lambda eng, txt, dest, att, seed, emo, voice: 24000,
            release_fn=lambda e: None,
        )
        try:
            proxy = td.DaemonEngineProxy(
                cfg,
                direct_factory=forbid_direct,
                dp=dp,
                idle_s=5.0,
                repo_root=tmp_path,
                base_dir=short_sock_dir,
                auto_start=False,
            )
            with pytest.raises(RuntimeError, match="corrupted weights"):
                proxy.synthesize("测试", tmp_path / "fail.wav", attempt=1, seed=7)
            assert direct_calls == 0
            assert proxy.fell_back is False
            err_text = capsys.readouterr().err
            assert "守护不可用" not in err_text
            assert "回退" not in err_text
        finally:
            srv.request_stop()
            th.join(timeout=3.0)

    def test_p1_2_client_disconnect_mid_synth_aborts_commit_and_cleans_tmp(
        self, tmp_path: Path, short_sock_dir: Path
    ):
        """P1-2：客户端推理中途断连后，守护跳过 os.replace、清理 .tmp，不落迟到 wav，且守护保持健康。"""
        cfg = _make_cfg(tmp_path)
        dp = td.daemon_paths(repo_root=tmp_path, base_dir=short_sock_dir)
        entered = threading.Event()
        proceed = threading.Event()
        finished = threading.Event()

        def controlled_synth(eng, txt, dest: Path, att, seed, emo, voice) -> int:
            if txt == "ABORT_ME":
                entered.set()
                proceed.wait(timeout=5.0)
                dest.write_bytes(b"late-orphan-bytes")
                finished.set()
                return 24000
            dest.write_bytes(b"healthy-next")
            return 24000

        srv, th = _start_thread_server(
            dp,
            idle_s=5.0,
            repo_root=tmp_path,
            loader=lambda c: {"m": 1},
            synthesizer=controlled_synth,
            release_fn=lambda e: None,
        )
        out_dir = tmp_path / "aborted_out"
        out_dir.mkdir()
        aborted_dest = out_dir / "probe.wav"
        try:
            raw_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            raw_sock.connect(str(dp.sock_path))
            req = {
                "op": "synthesize",
                "cfg": cfg,
                "text": "ABORT_ME",
                "dest": str(aborted_dest),
                "attempt": 1,
                "seed": 7,
                "emo_params": None,
                "voice": None,
            }
            raw_sock.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
            assert entered.wait(timeout=2.0)
            # 模拟客户端被 Ctrl-C / SIGTERM 终止而关闭连接
            raw_sock.close()
            time.sleep(0.05)
            proceed.set()
            assert finished.wait(timeout=2.0)
            # 等待服务端完成清理并释放推理锁
            next_dest = out_dir / "next.wav"
            r_next = td.send_request(
                dp.sock_path,
                {
                    "op": "synthesize",
                    "cfg": cfg,
                    "text": "OK_NEXT",
                    "dest": str(next_dest),
                    "attempt": 1,
                    "seed": 8,
                    "emo_params": None,
                    "voice": None,
                },
            )
            assert r_next == {"ok": True, "sample_rate": 24000, "cache_hit": True}
            assert next_dest.read_bytes() == b"healthy-next"
            assert not aborted_dest.exists(), "客户端断连后不应提交迟到的 dest 文件"
            stray_tmps = [p.name for p in out_dir.iterdir() if ".tmp" in p.name]
            assert stray_tmps == [], f"不应残留临时文件：{stray_tmps}"
        finally:
            proceed.set()
            srv.request_stop()
            th.join(timeout=3.0)

    def test_p1_3_default_synthesizer_atomic_staging_and_direct_daemon_equivalence(
        self, tmp_path: Path, short_sock_dir: Path
    ):
        """P1-3：覆盖生产桥接 `_default_synthesizer` 原子落盘/异常清理，以及守护路径与直跑路径的
        (text, attempt, seed, emo_params, voice) 逐字段等价性与连续两句种子透传。
        """
        # 1) 单元级验证 _default_synthesizer：中途抛错不留半截目标文件与 .tmp
        out_dir = tmp_path / "staging"
        out_dir.mkdir()
        target = out_dir / "seg-01.wav"

        class HalfFailEngine:
            def synthesize(self, text, dest: Path, attempt, seed, emo_params=None, voice=None):
                Path(dest).write_bytes(b"HALF_CORRUPT")
                raise RuntimeError("mid-write crash")

        with pytest.raises(RuntimeError, match="mid-write crash"):
            td._default_synthesizer(HalfFailEngine(), "测试", target, 1, 7, None, None)
        assert not target.exists(), "合成异常不得留下半截 dest"
        assert list(out_dir.iterdir()) == [], "合成异常不得残留 .tmp"

        # 2) should_commit=False 时取消提交并清理 .tmp
        class OkStubEngine:
            def synthesize(self, text, dest: Path, attempt, seed, emo_params=None, voice=None):
                Path(dest).write_bytes(b"FULL_OK")
                return 24000

        with pytest.raises(td._ClientAbortedError):
            td._default_synthesizer(
                OkStubEngine(), "测试", target, 1, 7, None, None, should_commit=lambda: False
            )
        assert not target.exists()
        assert list(out_dir.iterdir()) == []

        # 3) 端到端等价性：真实 _default_synthesizer（不传 fake_synth）+ 桩 Engine vs 直跑桩 Engine
        cfg = _make_cfg(tmp_path)
        dp = td.daemon_paths(repo_root=tmp_path, base_dir=short_sock_dir)
        daemon_calls: list[tuple] = []
        direct_calls: list[tuple] = []

        class RecordingEngine:
            def __init__(self, sink: list[tuple]):
                self._sink = sink

            def synthesize(self, text, dest: Path, attempt, seed, emo_params=None, voice=None):
                self._sink.append((text, attempt, seed, emo_params, voice))
                payload = json.dumps(
                    {"t": text, "a": attempt, "s": seed, "e": emo_params, "v": voice},
                    sort_keys=True,
                    ensure_ascii=False,
                ).encode("utf-8")
                Path(dest).write_bytes(payload)
                return 24000

        srv = td.TTSDaemonServer(
            dp,
            idle_s=10.0,
            repo_root=tmp_path,
            loader=lambda c: RecordingEngine(daemon_calls),
            synthesizer=None,  # 强制走生产默认 _default_synthesizer！
            release_fn=lambda e: None,
        )
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        assert srv.wait_ready(timeout=3.0)
        try:
            proxy = td.DaemonEngineProxy(
                cfg,
                direct_factory=lambda c: (_ for _ in ()).throw(AssertionError("不应回退")),
                dp=dp,
                idle_s=10.0,
                repo_root=tmp_path,
                base_dir=short_sock_dir,
                auto_start=False,
            )
            direct_eng = RecordingEngine(direct_calls)

            emo_a = {"icl_anchor_audio": "anc.wav", "icl_anchor_text": "轻快锚点。"}
            cases = [
                ("第一句台词。", 1, 7, emo_a, None),
                ("第二句换音色。", 2, 2007, None, "caocao"),
                ("第三句同种子校验。", 1, 7, None, None),
            ]
            for idx, (text, att, seed, emo, voice) in enumerate(cases, 1):
                d_wav = tmp_path / f"daemon-{idx}.wav"
                l_wav = tmp_path / f"direct-{idx}.wav"
                r_d = proxy.synthesize(text, d_wav, attempt=att, seed=seed, emo_params=emo, voice=voice)
                if voice is not None:
                    r_l = direct_eng.synthesize(text, l_wav, attempt=att, seed=seed, emo_params=emo, voice=voice)
                else:
                    r_l = direct_eng.synthesize(text, l_wav, attempt=att, seed=seed, emo_params=emo)
                assert r_d == r_l == 24000
                assert d_wav.read_bytes() == l_wav.read_bytes()

            assert daemon_calls == direct_calls
            assert not proxy.fell_back
        finally:
            srv.request_stop()
            th.join(timeout=3.0)

    def test_p1_3_and_p2_1_extra_fingerprint_sensitivity_and_path_strip(self, tmp_path: Path):
        """P1-3 + P2-1：覆盖 extra_fingerprint 全部子维及 _file_fp 前后空白规范化。"""
        anc = tmp_path / "anc.wav"
        anc.write_bytes(b"RIFF_ANC_0000001")
        v_ref = tmp_path / "caocao.wav"
        v_ref.write_bytes(b"RIFF_CAO_0000001")
        emo_anc = tmp_path / "emo_happy.wav"
        emo_anc.write_bytes(b"RIFF_EMO_0000001")

        cfg = _make_cfg(
            tmp_path,
            extra={
                "ref_text": "参考文本一",
                "lang_code": "zh",
                "icl_anchor_audio": "anc.wav",
                "icl_anchor_text": "中文锚点一",
                "voices": {
                    "caocao": {
                        "ref_audio": "caocao.wav",
                        "lang_code": "zh",
                    }
                },
                "emotions": {
                    "轻快": {
                        "icl_anchor_audio": "emo_happy.wav",
                        "icl_anchor_text": "轻快文本",
                    }
                },
            },
        )
        k0 = td.build_model_cache_key(cfg, repo_root=tmp_path)

        # P2-1：路径含前后空白与无空白必须同键，且改文件后仍敏感
        cfg_ws = {
            **cfg,
            "ref_audio": "  ref.wav  ",
            "icl_anchor_audio": "  anc.wav  ",
            "voices": {"caocao": {"ref_audio": "  caocao.wav  ", "lang_code": "zh"}},
            "emotions": {"轻快": {"icl_anchor_audio": "  emo_happy.wav  ", "icl_anchor_text": "轻快文本"}},
        }
        assert td.build_model_cache_key(cfg_ws, repo_root=tmp_path) == k0

        # 逐维敏感度校验
        assert td.build_model_cache_key({**cfg, "ref_text": "参考文本二"}, repo_root=tmp_path) != k0
        assert td.build_model_cache_key({**cfg, "lang_code": "ja"}, repo_root=tmp_path) != k0
        assert td.build_model_cache_key({**cfg, "icl_anchor_text": "中文锚点二"}, repo_root=tmp_path) != k0

        # 修改 icl_anchor_audio 内容与 mtime_ns（带空白配置同样必须敏感）
        st_anc = anc.stat()
        anc.write_bytes(b"RIFF_ANC_0000002")
        os.utime(anc, ns=(st_anc.st_atime_ns, st_anc.st_mtime_ns + 5_000_000))
        k_anc_changed = td.build_model_cache_key(cfg_ws, repo_root=tmp_path)
        assert k_anc_changed != k0

        # 修改命名音色 voices[caocao].ref_audio
        st_v = v_ref.stat()
        v_ref.write_bytes(b"RIFF_CAO_0000002")
        os.utime(v_ref, ns=(st_v.st_atime_ns, st_v.st_mtime_ns + 5_000_000))
        k_voice_changed = td.build_model_cache_key(cfg_ws, repo_root=tmp_path)
        assert k_voice_changed != k_anc_changed

        # 修改情绪覆盖锚点 emotions[轻快].icl_anchor_audio
        st_e = emo_anc.stat()
        emo_anc.write_bytes(b"RIFF_EMO_0000002")
        os.utime(emo_anc, ns=(st_e.st_atime_ns, st_e.st_mtime_ns + 5_000_000))
        k_emo_changed = td.build_model_cache_key(cfg_ws, repo_root=tmp_path)
        assert k_emo_changed != k_voice_changed

    def test_p2_2_meta_json_refreshes_loaded_even_if_first_synth_fails(
        self, tmp_path: Path, short_sock_dir: Path
    ):
        """P2-2：模型首次冷载成功但首句合成抛错时，盘上 .meta.json 仍须立即记录已加载模型。"""
        cfg = _make_cfg(tmp_path)
        dp = td.daemon_paths(repo_root=tmp_path, base_dir=short_sock_dir)
        srv, th = _start_thread_server(
            dp,
            idle_s=5.0,
            repo_root=tmp_path,
            loader=lambda c: {"m": 1},
            synthesizer=lambda eng, txt, dest, att, seed, emo, voice: (_ for _ in ()).throw(
                RuntimeError("模型产出全静音")
            ),
            release_fn=lambda e: None,
        )
        try:
            resp = td.send_request(
                dp.sock_path,
                {
                    "op": "synthesize",
                    "cfg": cfg,
                    "text": "首句失败",
                    "dest": str(tmp_path / "fail.wav"),
                    "attempt": 1,
                    "seed": 7,
                    "emo_params": None,
                    "voice": None,
                },
            )
            assert resp["ok"] is False
            meta = json.loads(dp.meta_path.read_text(encoding="utf-8"))
            assert meta["loaded"] is not None
            assert meta["loaded"]["engine"] == "qwen3_tts"
        finally:
            srv.request_stop()
            th.join(timeout=3.0)

    def test_p1_3_tts_daemon_imports_paths_first_and_zero_top_level_ml(self):
        """P1-3：确认 pipeline/tts_daemon.py 顶层无 HF/ML 导入，且 `from . import paths` 排在首个非标准库导入前。"""
        from tests.test_repo_guards import HF_ML_PACKAGES

        src_path = Path(__file__).resolve().parent.parent / "pipeline" / "tts_daemon.py"
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename="pipeline/tts_daemon.py")
        stdlib = sys.stdlib_module_names
        first_paths_line: int | None = None
        first_non_stdlib_line: int | None = None
        top_ml: list[str] = []

        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in HF_ML_PACKAGES:
                        top_ml.append(alias.name)
                    if top not in stdlib and first_non_stdlib_line is None:
                        first_non_stdlib_line = node.lineno
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                top = mod.split(".")[0] if mod else ""
                names = {a.name for a in node.names}
                if top in HF_ML_PACKAGES:
                    top_ml.append(mod)
                is_paths = node.level >= 1 and mod == "" and "paths" in names
                if is_paths and first_paths_line is None:
                    first_paths_line = node.lineno
                if (node.level >= 1 or (top and top not in stdlib)) and first_non_stdlib_line is None:
                    first_non_stdlib_line = node.lineno

        assert top_ml == [], f"tts_daemon.py 顶层禁止导入 HF/ML 包：{top_ml}"
        assert first_paths_line is not None, "tts_daemon.py 必须导入 paths"
        assert first_paths_line == first_non_stdlib_line, (
            f"from . import paths（行 {first_paths_line}）必须排在首个非标准库导入前（行 {first_non_stdlib_line}）"
        )
