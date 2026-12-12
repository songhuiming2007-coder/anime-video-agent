"""桌面端只读 Python Query Worker 单元测试（Perf v2 P3）。"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pipeline.agent import query_worker as qw

REPO = Path(__file__).resolve().parent.parent


def _make_episode(tmp_path: Path, name: str = "2026-12-12-qw") -> Path:
    ep = tmp_path / name
    ep.mkdir(parents=True)
    (ep / "01-topic.md").write_text("# 选题\n类型：杂谈\n", encoding="utf-8")
    (ep / "02-script.draft.md").write_text("# 草稿\n", encoding="utf-8")
    (ep / "02-script.md").write_text(
        "## 段落 1\n\n配音：雪乃和大老师都没想到。\n\n画面：\n  查询: 甲\n",
        encoding="utf-8",
    )
    return ep


class TestAllowlist:
    def test_exact_readonly_allowlist(self) -> None:
        assert qw.ALLOWED_OPS == frozenset({
            "STATUS",
            "VOICE_INFO",
            "AUTH_STATUS",
            "PROBE_MODEL_LIST",
            "PROJECT_META",
            "SCRIPT_STAT",
        })

    @pytest.mark.parametrize("bad_op", [
        "APPROVE",
        "REJECT",
        "REVIEW_APPROVE",
        "SAVE_SCRIPT",
        "SEAL_SCRIPT",
        "VOICE_ADD",
        "VOICE_REVERT",
        "VOICE_RETRACT",
        "VOICE_GLOBAL",
        "RUN_TTS",
        "RUN_TTS_APPLY_PATCH",
        "AUTH_START",
        "AUTH_COMPLETE",
        "AUTH_LOGOUT",
        "NEW_EPISODE",
        "IMPORT_COVER",
        "UNKNOWN_OP",
        "",
    ])
    def test_rejects_write_and_unknown_ops_without_executing(self, bad_op: str) -> None:
        called = False

        def sentinel(_args: dict) -> int:
            nonlocal called
            called = True
            return 0

        resp = qw.handle_request(
            {"id": "req-bad", "op": bad_op, "args": {}},
            handlers={bad_op: sentinel},
        )
        assert called is False
        assert resp["id"] == "req-bad"
        assert resp["ok"] is False
        assert resp["returncode"] == 2
        assert resp["stdout"] == ""
        assert resp["stdoutOverflow"] is False
        assert "拒绝非白名单" in resp["stderr"]

    def test_rejects_non_dict_request_or_args(self) -> None:
        r1 = qw.handle_request(["STATUS"])
        assert r1["ok"] is False and r1["returncode"] == 2
        r2 = qw.handle_request({"id": "a1", "op": "STATUS", "args": "bad"})
        assert r2["id"] == "a1" and r2["ok"] is False and r2["returncode"] == 2


class TestIsolationAndResilience:
    def test_stdout_and_stderr_pollution_do_not_corrupt_jsonl_protocol(self) -> None:
        def noisy_handler(_args: dict) -> int:
            print("杂音第一行")
            print('{"nested": "quote\nbreak"}')
            print("stderr 噪声", file=sys.stderr)
            return 0

        in_buf = io.StringIO(
            json.dumps({"id": "r1", "op": "STATUS", "args": {}}, ensure_ascii=False) + "\n"
            + json.dumps({"id": "r2", "op": "STATUS", "args": {}}, ensure_ascii=False) + "\n"
        )
        out_buf = io.StringIO()
        rc = qw.run_loop(in_buf, out_buf, handlers={"STATUS": noisy_handler})
        assert rc == 0

        lines = out_buf.getvalue().splitlines()
        assert len(lines) == 2
        frames = [json.loads(line) for line in lines]
        assert [f["id"] for f in frames] == ["r1", "r2"]
        assert all(f["ok"] is True and f["returncode"] == 0 for f in frames)
        assert "杂音第一行" in frames[0]["stdout"]
        assert "stderr 噪声" in frames[0]["stderr"]

    def test_single_request_exception_system_exit_and_bad_json_do_not_crash_worker(self) -> None:
        def boom_handler(args: dict) -> int:
            mode = args.get("mode")
            if mode == "exc":
                raise RuntimeError("boom!")
            if mode == "sysexit":
                raise SystemExit(7)
            if mode == "sysexit_msg":
                raise SystemExit("bad-config")
            print("ok-after-errors")
            return 0

        req_lines = [
            "{broken-json",
            json.dumps({"id": "e1", "op": "STATUS", "args": {"mode": "exc"}}),
            json.dumps({"id": "e2", "op": "STATUS", "args": {"mode": "sysexit"}}),
            json.dumps({"id": "e3", "op": "STATUS", "args": {"mode": "sysexit_msg"}}),
            json.dumps({"id": "ok1", "op": "STATUS", "args": {"mode": "ok"}}),
        ]
        out_buf = io.StringIO()
        rc = qw.run_loop(io.StringIO("\n".join(req_lines) + "\n"), out_buf, handlers={"STATUS": boom_handler})
        assert rc == 0

        frames = [json.loads(line) for line in out_buf.getvalue().splitlines()]
        assert len(frames) == 5
        assert frames[0]["ok"] is False and frames[0]["returncode"] == 2
        assert frames[1]["id"] == "e1" and frames[1]["ok"] is False and frames[1]["returncode"] == 1
        assert "boom!" in frames[1]["stderr"]
        assert frames[2]["id"] == "e2" and frames[2]["ok"] is False and frames[2]["returncode"] == 7
        assert frames[3]["id"] == "e3" and frames[3]["ok"] is False and frames[3]["returncode"] == 1
        assert "bad-config" in frames[3]["stderr"]
        assert frames[4]["id"] == "ok1" and frames[4]["ok"] is True and frames[4]["stdout"].strip() == "ok-after-errors"

    def test_stdout_overflow_exact_boundary_and_utf8_safety(self) -> None:
        # 刚好等于上限：不溢出
        def exact_handler(_args: dict) -> int:
            sys.stdout.write("a" * 64)
            return 0

        at_cap = qw.handle_request(
            {"id": "cap", "op": "STATUS", "args": {}, "stdoutMax": 64},
            handlers={"STATUS": exact_handler},
        )
        assert at_cap["ok"] is True
        assert at_cap["stdoutOverflow"] is False
        assert at_cap["stdout"] == "a" * 64

        # 超过上限 1 字节（含多字节中文）：置 stdoutOverflow=True，ok=False，UTF-8 无损坏
        def over_handler(_args: dict) -> int:
            sys.stdout.write("雪" * 30)  # 90 bytes > 64
            return 0

        over = qw.handle_request(
            {"id": "over", "op": "STATUS", "args": {}, "stdoutMax": 64},
            handlers={"STATUS": over_handler},
        )
        assert over["ok"] is False
        assert over["stdoutOverflow"] is True
        assert over["returncode"] == 0
        assert "\ufffd" not in over["stdout"]

    def test_handler_cannot_consume_next_request_from_stdin(self) -> None:
        def greedy_reader(_args: dict) -> int:
            got = sys.stdin.read()
            print(f"stdin=[{got}]")
            return 0

        in_buf = io.StringIO(
            json.dumps({"id": "g1", "op": "STATUS", "args": {}}) + "\n"
            + json.dumps({"id": "g2", "op": "STATUS", "args": {}}) + "\n"
        )
        out_buf = io.StringIO()
        assert qw.run_loop(in_buf, out_buf, handlers={"STATUS": greedy_reader}) == 0
        frames = [json.loads(line) for line in out_buf.getvalue().splitlines()]
        assert [f["id"] for f in frames] == ["g1", "g2"]
        assert frames[0]["stdout"].strip() == "stdin=[]"
        assert frames[1]["stdout"].strip() == "stdin=[]"


class TestBuiltinHandlersAndSubprocess:
    def test_status_and_script_stat_and_project_meta_on_real_temp_dirs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pipeline import paths

        monkeypatch.setattr(paths, "ROOT", tmp_path)
        monkeypatch.setattr(paths, "DATA", tmp_path / "data")
        monkeypatch.setattr(paths, "EPISODES", tmp_path / "data" / "episodes")
        ep = _make_episode(tmp_path / "data" / "episodes")

        st_resp = qw.handle_request({"id": "s1", "op": "STATUS", "args": {"ep": str(ep)}})
        assert st_resp["ok"] is True and st_resp["returncode"] == 0
        parsed = json.loads(st_resp["stdout"])
        assert parsed["episode_name"] == ep.name
        assert parsed["current_step"] == "02.5 人审改稿"

        stat_resp = qw.handle_request({"id": "ss1", "op": "SCRIPT_STAT", "args": {"ep": str(ep)}})
        assert stat_resp["ok"] is True and stat_resp["returncode"] == 0
        stat_data = json.loads(stat_resp["stdout"])
        assert stat_data["script"]["size"] == (ep / "02-script.md").stat().st_size
        assert stat_data["script"]["mtimeNs"] == str((ep / "02-script.md").stat().st_mtime_ns)
        assert stat_data["draft"]["size"] == (ep / "02-script.draft.md").stat().st_size

        # 非企划目录 → PROJECT_META 返回 code=2（与 cli.py 一致）
        pm_bad = qw.handle_request({"id": "pm1", "op": "PROJECT_META", "args": {"proj": str(ep)}})
        assert pm_bad["ok"] is False and pm_bad["returncode"] == 2

        # 合法企划目录 → PROJECT_META 返回 ok=True
        proj = tmp_path / "data" / "episodes" / "proj-a"
        proj.mkdir(parents=True)
        (proj / "00-project.md").write_text("# 企划\n", encoding="utf-8")
        pm_ok = qw.handle_request({"id": "pm2", "op": "PROJECT_META", "args": {"proj": str(proj)}})
        assert pm_ok["ok"] is True and pm_ok["returncode"] == 0
        assert json.loads(pm_ok["stdout"])["has_project_file"] is True

        # VOICE_INFO：真实走 cli._cmd_voice_info（无 02-script.md 报 code=1，有稿件返回 v1 schema）
        vi_resp = qw.handle_request({"id": "vi1", "op": "VOICE_INFO", "args": {"ep": str(ep)}})
        assert vi_resp["ok"] is True and vi_resp["returncode"] == 0, vi_resp["stderr"]
        vi_data = json.loads(vi_resp["stdout"])
        assert vi_data["v"] == 1
        assert len(vi_data["segments"]) == 1

        # PROBE_MODEL_LIST：复用 model_switch.probe_models_and_efforts_payload（注入返回值，不触网）
        from pipeline.agent import model_switch

        monkeypatch.setattr(
            model_switch,
            "probe_models_and_efforts_payload",
            lambda root=None: {
                "items": ["m1"],
                "efforts": ["low", "high"],
                "model_efforts": {"m1": ["low", "high"]},
                "model_sources": {},
                "active_model": "m1",
            },
        )
        ml_resp = qw.handle_request({"id": "ml1", "op": "PROBE_MODEL_LIST", "args": {}})
        assert ml_resp["ok"] is True and ml_resp["returncode"] == 0
        assert json.loads(ml_resp["stdout"])["items"] == ["m1"]

    def test_subprocess_jsonl_roundtrip_and_clean_eof_exit(self, tmp_path: Path) -> None:
        ep = _make_episode(tmp_path)
        payload = "\n".join([
            json.dumps({"id": "1", "op": "STATUS", "args": {"ep": str(ep)}}),
            json.dumps({"id": "2", "op": "SCRIPT_STAT", "args": {"ep": str(ep)}}),
            json.dumps({"id": "3", "op": "APPROVE", "args": {"ep": str(ep)}}),
            json.dumps({"id": "4", "op": "AUTH_STATUS", "args": {}}),
        ]) + "\n"
        env = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "PYTHONUNBUFFERED": "1",
        }
        proc = subprocess.run(
            [sys.executable, "-m", "pipeline.agent.query_worker"],
            input=payload,
            text=True,
            capture_output=True,
            cwd=REPO,
            env=env,
            timeout=15,
        )
        assert proc.returncode == 0, proc.stderr
        lines = proc.stdout.splitlines()
        assert len(lines) == 4
        frames = [json.loads(line) for line in lines]
        assert [f["id"] for f in frames] == ["1", "2", "3", "4"]
        assert frames[0]["ok"] is True
        assert json.loads(frames[0]["stdout"])["episode_name"] == ep.name
        assert frames[1]["ok"] is True
        assert json.loads(frames[1]["stdout"])["script"]["size"] > 0
        assert frames[2]["ok"] is False and frames[2]["returncode"] == 2
        assert frames[3]["returncode"] in (0, 1)
        assert json.loads(frames[3]["stdout"])
