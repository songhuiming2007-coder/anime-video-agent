"""`pipeline/tts_daemon.py` 与 `pipeline/tts.py` 短保活推理守护进程单测（Perf v2 P4）。

严守 AGENTS.md §三：绝不 mock 真实模型或 ffmpeg；在可注入回调边界测完整 Unix Domain Socket
协议、UID/权限安全校验、缓存键五维敏感度、先释旧权再载新权、空闲自动退休、异常隔离、
客户端连接失败回退直跑、`voice.daemon_idle_s = 0` 禁用与 `--daemon-status` / `--daemon-stop` CLI。
"""

from __future__ import annotations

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
