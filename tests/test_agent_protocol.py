"""协议端到端（Spec 9 §7.1 TP-*，PR3）。

子进程 + 本地假端点 + **测试侧 import 钩子**注入测试工具（生产代码零钩子）。
假端点按 §7 的规则校验「每条带 tool_calls 的 assistant，紧随其后的连续 tool 消息恰好覆盖
其全部 id」，否则返回 400 —— 配对修复的真实检验就在这里。
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from pipeline.agent import protocol as proto

REPO = Path(__file__).resolve().parent.parent
KEY = "sk-proto-test"

# 测试侧注入的工具（sitecustomize 里注册，生产代码零钩子）
_TOOL_HOOK = '''
import os, subprocess, sys

from pipeline import paths

paths.ROOT = __import__("pathlib").Path(os.environ["AVA_PROTO_ROOT"])
paths.DATA = paths.ROOT / "data"

if os.environ.get("AVA_PROTO_PKG_EXT"):
    # D83：测试替身模块（如 pipeline.leak_probe）从这个目录导入；协议进程与它拉起的作业子进程
    # 都经 PYTHONPATH 载入本钩子，所以两边都认得。白名单另由 AVA_PROTO_EXTRA_MODULES 追加。
    import pipeline

    pipeline.__path__.append(os.environ["AVA_PROTO_PKG_EXT"])


def _install():
    from pipeline.agent.tools import TOOL_SCHEMAS, _TOOL_IMPLS

    def test_writer(args, ctx):
        """TP-1：三种写者都往 fd 1 与 stderr 里塞东西。"""
        print("PRINT-TO-STDOUT")
        os.write(1, b"OSWRITE-TO-FD1\\n")
        subprocess.run(["echo", "ECHO-VIA-SUBPROCESS"], check=False)
        print("PRINT-TO-STDERR", file=sys.stderr)
        return {"ok": True, "wrote": True}

    def test_ping(args, ctx):
        return {"ok": True, "pong": True}

    def test_slow(args, ctx):
        time.sleep(float(args.get("seconds") or 3))
        return {"ok": True, "slept": True}

    import time  # noqa: E402

    def test_stdin_child(args, ctx):
        """TP-13：真子进程读 stdin。fd 0 已换成 /dev/null → 立刻得 EOF（读到 0 字节）。"""
        try:
            proc = subprocess.run(
                [sys.executable, "-c", "import sys; print(len(sys.stdin.read()))"],
                capture_output=True, text=True, timeout=float(args.get("seconds") or 5),
            )
        except subprocess.TimeoutExpired:
            return {"ok": True, "stdin_bytes": -1}  # 卡住了 = fd 0 没换成 /dev/null
        return {"ok": True, "stdin_bytes": int((proc.stdout or "-1").strip())}

    for name, impl, side in (("test_writer", test_writer, False), ("test_ping", test_ping, False),
                             ("test_slow", test_slow, True), ("test_stdin_child", test_stdin_child, True)):
        TOOL_SCHEMAS[name] = {
            "name": name, "side_effect": side, "adr": "test",
            "description": f"测试用 {name}",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        }
        _TOOL_IMPLS[name] = impl

    from pipeline.agent import tools as _tools

    for _module in filter(None, os.environ.get("AVA_PROTO_EXTRA_MODULES", "").split(",")):
        _tools.PIPELINE_MODULES.add(_module)

    if os.environ.get("AVA_PROTO_STOP_POINT"):
        # TP-12：造一个挂起的停机点，否则 `stop_points.items` 恒为空集，
        # 键集合断言一个元素都遍历不到（MUT-32 就是这样漏网的）。
        from pipeline import approvals

        class _Artifact:
            path = "data/episodes/01-smoke/02-script.draft.md"

        class _StopPoint:
            approval_id = "ap-test-1"
            type = "job"
            created_at = "2026-01-01T00:00:00Z"
            note = "测试用挂起停机点"
            artifacts = (_Artifact(),)
            options = ("approve", "reject")

        approvals.list_pending = lambda ep_dir: [_StopPoint()]


_install()
'''


# ---------------------------------------------------------------------------
# 假端点（校验配对）
# ---------------------------------------------------------------------------


class FakeEndpoint:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.replies: list[dict] = []
        self.bad_pairings = 0
        self.usage: dict | None = None  # D64：设了就随响应带 usage（真实服务商的 prompt_tokens 形态）
        # D80：会话首轮结束后 core 后台起名的请求另记一处、另行回复——不占剧本序号，也不进 requests
        # （各用例按「第 n 次主循环请求取第 n 条回复」写剧本，标题请求混进来会让后面每一轮都错位）
        self.title_requests: list[dict] = []
        self.title_reply = "测试会话"
        # 设了 (HTTP 状态, 报错原文) 就让主循环请求全部失败（2026-10-13：代理侧模型名失效，请求一到即 400）
        self.fail: tuple[int, str] | None = None
        # D91：GET /models 的列表（/model 命令与桌面端按钮校验模型名用）
        self.models: list[str] = ["mock", "kimi-k3", "gemini-x"]
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # 静音
                return

            def do_GET(self) -> None:  # noqa: N802
                if not self.path.rstrip("/").endswith("/models"):
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                payload = json.dumps({"object": "list", "data": [{"id": m} for m in endpoint.models]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = json.loads(raw.decode("utf-8"))
                if _is_title_request(body):
                    endpoint.title_requests.append(body)
                    payload = json.dumps({"choices": [{"message": {"role": "assistant", "content": endpoint.title_reply}}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                endpoint.requests.append(body)
                if endpoint.fail is not None:
                    payload = json.dumps({"error": {"message": endpoint.fail[1]}}).encode()
                    self.send_response(endpoint.fail[0])
                elif not _pairing_ok(body.get("messages") or []):
                    endpoint.bad_pairings += 1
                    payload = json.dumps({"error": {"message": "tool messages not paired"}}).encode()
                    self.send_response(400)
                else:
                    index = min(len(endpoint.requests) - 1, max(0, len(endpoint.replies) - 1))
                    message = endpoint.replies[index] if endpoint.replies else {"role": "assistant", "content": "好"}
                    reply: dict = {"choices": [{"message": message}]}
                    if endpoint.usage is not None:
                        reply["usage"] = endpoint.usage
                    payload = json.dumps(reply).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _is_title_request(body: dict) -> bool:
    """D80：core 的起名请求 = 首条是 `session_titles.PROMPT` 的系统消息（不带 tools）。"""
    from pipeline.agent.session_titles import PROMPT

    messages = body.get("messages") or []
    return bool(messages) and messages[0].get("role") == "system" and messages[0].get("content") == PROMPT


def _pairing_ok(messages: list[dict]) -> bool:
    index = 0
    while index < len(messages):
        calls = messages[index].get("tool_calls") or []
        if calls:
            ids = [str(c.get("id")) for c in calls]
            following: list[str] = []
            cursor = index + 1
            while cursor < len(messages) and messages[cursor].get("role") == "tool":
                following.append(str(messages[cursor].get("tool_call_id")))
                cursor += 1
            if following != ids:
                return False
            index = cursor
            continue
        index += 1
    return True


@pytest.fixture
def endpoint():
    server = FakeEndpoint()
    try:
        yield server
    finally:
        server.close()


# ---------------------------------------------------------------------------
# 子进程驱动
# ---------------------------------------------------------------------------


class Protocol:
    def __init__(self, root: Path, endpoint: FakeEndpoint, episode: str = "01-smoke",
                 extra: list[str] | None = None, tmp: Path | None = None,
                 env: dict[str, str] | None = None) -> None:
        self.endpoint = endpoint
        hook_dir = (tmp or root / "hook")
        hook_dir.mkdir(parents=True, exist_ok=True)
        (hook_dir / "sitecustomize.py").write_text(_TOOL_HOOK, encoding="utf-8")
        child_env = dict(os.environ)
        child_env["PYTHONPATH"] = os.pathsep.join([str(REPO), str(hook_dir)])
        child_env["AVA_PROTO_ROOT"] = str(root)
        child_env["AVA_TEST_KEY"] = KEY
        child_env["PYTHONDONTWRITEBYTECODE"] = "1"
        child_env.pop("CPA_API_KEY", None)
        child_env.update(env or {})
        env = child_env
        argv = [sys.executable, "-m", "pipeline.agent.protocol", episode]
        argv.extend(extra or [])
        self.proc = subprocess.Popen(
            argv, cwd=REPO, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1,
        )
        self.frames: list[dict] = []
        # 按**类型**各记一个已返回计数：帧流里不同帧会交错（assistant 与 turn_finished 同时到），
        # 全局游标要么吞掉前一类、要么回头取到启动期那帧；按类型计数才是稳的。
        self._seen: dict[str, int] = {}
        self._user_sent = 0  # 已发出的 user_message 数：协议里只有它开回合，且每回合恰好一个 turn_finished
        self.stderr_lines: list[str] = []
        self._frames: queue.Queue = queue.Queue()
        self._stdout_eof = False
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()

    def _pump_stdout(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if line:
                    self._frames.put(line)
        finally:
            self._frames.put(None)

    def _pump_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self.stderr_lines.append(line)

    # ---- 帧收发 ----

    def send(self, frame: dict) -> None:
        """发一条入站帧：公共键 `v` 在这里统一补上（§3.1；测试体只写类型相关的键）。"""
        assert self.proc.stdin is not None
        if frame.get("t") == "user_message":
            self._user_sent += 1
        self.proc.stdin.write(json.dumps({"v": 1, **frame}, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def send_raw(self, text: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(text)
        self.proc.stdin.flush()

    def next_frame(self, timeout: float = 30.0) -> dict:
        if self._stdout_eof:
            raise queue.Empty
        raw = self._frames.get(timeout=timeout)
        if raw is None:
            self._stdout_eof = True
            raise queue.Empty
        frame = json.loads(raw)
        self.frames.append(frame)
        return frame

    def wait_for(self, kind: str, timeout: float = 60.0) -> dict:
        """按类型等一帧。**先看已读过的帧**——否则「等 turn_finished 时顺手读掉的
        assistant 帧」会在后续 wait_for("assistant") 里凭空消失（帧流是有序的，不能只看新的）。"""
        want = self._seen.get(kind, 0)
        end = time.time() + timeout
        while True:
            matches = [f for f in self.frames if f.get("t") == kind]
            if len(matches) > want:
                self._seen[kind] = want + 1
                return matches[want]
            if time.time() >= end:
                break
            # 审批卡只在回合内出现：发出的回合全部结束仍没等到，就不会再来了——立即失败，
            # 不干等 60 s（变异 M16-1 / S9-MUT-51 跳过审批卡时，原先每条用例白等到超时，整轮被记 ABORTED）
            finished = sum(1 for f in self.frames if f.get("t") == "turn_finished")
            if kind == "request" and self._user_sent and finished >= self._user_sent:
                break
            try:
                self.next_frame(timeout=max(0.1, end - time.time()))
            except queue.Empty:
                break
        dump = Path(f"/tmp/proto_fail_{self.proc.pid}.log")
        dump.write_text("".join(self.stderr_lines), encoding="utf-8")
        raise AssertionError(
            f"等不到 {kind}（子进程 stderr 全文 → {dump}）；已收到 {[f.get('t') for f in self.frames]}"
            f"；want={want} seen={self._seen}；子进程 rc={self.proc.poll()}"
            f"；stderr 尾部={'|'.join(self.stderr_lines[-40:])[-3000:]}"
        )

    def wait_for_ready(self, timeout: float = 60.0) -> dict:
        """等到 ready，并**消费掉回合外那帧 `stop_points`**（它的 turn_id 是 null）。"""
        ready = self.wait_for("ready", timeout)
        self.wait_for("stop_points", timeout=10)
        return ready

    def kinds(self) -> list[str]:
        return [f.get("t") for f in self.frames]

    def close_input(self) -> None:
        if self.proc.stdin is not None:
            self.proc.stdin.close()

    def finish(self, timeout: float = 30.0) -> int:
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
            return -9

    def drain(self, timeout: float = 5.0) -> None:
        """把还没读的帧读完（`kinds()` 只反映读过的帧，不排空会漏掉 bye）。"""
        end = time.time() + timeout
        while time.time() < end:
            try:
                self.next_frame(timeout=max(0.05, end - time.time()))
            except queue.Empty:
                return

    def shutdown(self) -> int:
        self.send({"t": "shutdown"})
        rc = self.finish()
        self.drain(0.5)
        return rc


@pytest.fixture
def world(tmp_path: Path, endpoint: FakeEndpoint):
    """假仓库根：config/agent.json 指向假端点，data/ 齐备，工具表带测试工具。"""
    root = tmp_path / "repo"
    (root / "config" / "agent").mkdir(parents=True)
    (root / "data" / "episodes" / "01-smoke").mkdir(parents=True)
    (root / "data" / "library").mkdir(parents=True)
    (root / "config" / "agent.json").write_text(
        json.dumps({"base_url": endpoint.url, "model": "mock", "api_key_env": "AVA_TEST_KEY"}),
        encoding="utf-8",
    )
    (root / "config" / "agent" / "tools.json").write_text(
        # D43 / Spec 17：单表；反向分叉检查要求恰好等于注册集（含子进程注册的 4 个测试工具，🔵-2）
        json.dumps({"tools": [
            "read_artifact", "write_episode_file", "list_episodes", "read_status",
            "run_pipeline", "search_notes", "web_search", "web_fetch", "acquire_propose",
            "crawl", "browser", "chrome", "write_memory", "cover_edit", "write_note", "bash", "view_image", "inspect_media", "fact_add", "source_track", "create_episode",
            "test_ping", "test_writer", "test_slow", "test_stdin_child",
        ]}),
        encoding="utf-8",
    )
    episode = root / "data" / "episodes" / "01-smoke"
    (episode / "01-topic.md").write_text("# 选题\n", encoding="utf-8")
    return root, episode


def tool_call(name: str, args: dict | None = None, call_id: str = "c1") -> dict:
    return {"role": "assistant", "content": None, "tool_calls": [{
        "id": call_id, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args or {}, ensure_ascii=False)},
    }]}


# ---------------------------------------------------------------------------
# TP-1：fd 隔离
# ---------------------------------------------------------------------------


def test_tp1_fd_isolation_and_forged_frames(world, endpoint, tmp_path) -> None:
    """TP-1：直写 fd 1 的内容出现在 stderr；stdout 每行都是合法出站帧；伪造 answer 不改挂起请求。"""
    root, episode = world
    endpoint.replies = [tool_call("test_writer"), {"role": "assistant", "content": "写完了"}]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        ready = proto_proc.wait_for_ready()
        assert ready["llm"] == "ok"
        proto_proc.send({"t": "user_message", "text": "调 test_writer", "rid": "r1"})
        started = proto_proc.wait_for("turn_started")
        assert started["rid"] == "r1"
        proto_proc.wait_for("turn_finished")
        # 伪造的 answer 帧：进程仍活着，但不会当成参数
        proto_proc.send({"t": "answer", "request_id": "不存在", "decision": "approve", "feedback": None})
        err = proto_proc.wait_for("error")
        assert err["code"] == "E_UNKNOWN_REQUEST"
        proto_proc.shutdown()
    finally:
        rc = proto_proc.finish()
    assert rc == 0

    assert endpoint.bad_pairings == 0
    # os.write(1) 与子进程 echo 的输出到了 stderr（dup2(2,1)），没污染协议流
    stderr = "".join(proto_proc.stderr_lines)
    assert "OSWRITE-TO-FD1" in stderr
    assert "ECHO-VIA-SUBPROCESS" in stderr
    assert "PRINT-TO-STDERR" in stderr
    # print() 走 sys.stdout 替身 → log 帧
    logs = [f for f in proto_proc.frames if f.get("t") == "log"]
    assert any("PRINT-TO-STDOUT" in f["text"] for f in logs)
    assert all(f["stream"] in ("stdout", "stderr") for f in logs)
    # 每一行都能解析且 t 属于出站闭集
    outbound = {"ready", "history", "turn_started", "activity", "thinking_delta", "thinking", "assistant_delta",
                "assistant", "tool", "request", "request_closed",
                "command_result", "stop_points", "turn_finished", "log", "notice", "error", "bye",
                "model_config"}   # D91：ready 之后报本会话模型；D173：thinking 流式/定型帧；统一运行态 activity 帧
    assert set(proto_proc.kinds()) <= outbound


# ---------------------------------------------------------------------------
# TP-2 / TP-3：正常一轮与工具卡
# ---------------------------------------------------------------------------


def test_tp2_normal_turn_frame_sequence(world, endpoint, tmp_path) -> None:
    """TP-2：正常一轮的帧序列与计数。"""
    root, episode = world
    endpoint.replies = [{"role": "assistant", "content": "收到"}]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "在吗"})
        proto_proc.wait_for("turn_finished")
        answer = proto_proc.wait_for("assistant")
        assert answer["kind"] == "answer" and answer["text"] == "收到"
        stop = proto_proc.wait_for("stop_points")
        assert stop["turn_id"] == answer["turn_id"]
        assert stop["items"] == [], "没有挂起停机点时 items 必须为空集（可空那一半）"
        assert proto_proc.shutdown() == 0
    finally:
        proto_proc.proc.kill()

    kinds = proto_proc.kinds()
    assert kinds[0] == "ready" and kinds[-1] == "bye", kinds
    # 启动期那帧 stop_points 的 turn_id 为 null（§4.7 回合外帧），不算本轮
    turn_frames = [f["t"] for f in proto_proc.frames
                   if f.get("t") in ("turn_started", "assistant", "turn_finished", "stop_points")
                   and f.get("turn_id")]
    assert turn_frames == ["turn_started", "assistant", "turn_finished", "stop_points"], kinds
    finished = [f for f in proto_proc.frames if f.get("t") == "turn_finished"][0]
    assert finished["stopped"] == "done" and finished["llm_calls"] == 1


def test_d52_blocked_turn_sends_notice_with_pattern(world, endpoint, tmp_path) -> None:
    """D52 TS-4 / N52：回合被出网断言拦下时，turn_finished 之前有一帧带模式名的 notice。

    人亲手打出的受限路径照旧拦（Spec 16 §10 Q2）；改前桌面端只收到 turn_finished{blocked}。
    """
    root, episode = world
    endpoint.replies = [{"role": "assistant", "content": "不该走到这里"}]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "Cloud.Local.JSON 里 token 是 SEKRIT-42"})
        finished = proto_proc.wait_for("turn_finished")
        proto_proc.wait_for("stop_points")
        assert proto_proc.shutdown() == 0
    finally:
        proto_proc.proc.kill()

    assert finished["stopped"] == "blocked" and finished["llm_calls"] == 0
    assert endpoint.requests == [], "被拦的请求一条都不该发出"
    frames = proto_proc.frames
    start = next(i for i, f in enumerate(frames)
                 if f.get("t") == "turn_started" and f.get("turn_id") == finished["turn_id"])
    end = next(i for i, f in enumerate(frames)
               if f.get("t") == "stop_points" and f.get("turn_id") == finished["turn_id"])
    turn_frames = frames[start:end + 1]  # 启动期另有回合外 notice，不算本轮
    kinds = [f["t"] for f in turn_frames]
    assert kinds == ["turn_started", "notice", "turn_finished", "stop_points"], kinds
    notice = next(f for f in turn_frames if f["t"] == "notice")
    assert notice["level"] == "error" and notice["code"] == "egress_blocked"
    assert "「cloud.local.json」" in notice["text"]
    assert "SEKRIT-42" not in notice["text"], "notice 只给模式名，不转述请求内容"
    assert finished["tool_calls"] == 0 and finished["wrapup"] == "none"


def test_failed_turn_sends_error_notice_and_logs_error(world, endpoint, tmp_path) -> None:
    """2026-10-13：请求一到就被拒（代理侧模型名失效）的回合，原先桌面端只收到 turn_finished{error, llm_calls 0}，
    看不到原因、会话日志也不记。现在 turn_finished 之前有一帧 turn_failed notice 带报错原文，turn_end 记 error。"""
    root, episode = world
    endpoint.fail = (400, "unknown provider for model gemini-3.7-flash-high")
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "好了"})
        finished = proto_proc.wait_for("turn_finished")
        proto_proc.wait_for("stop_points")
        assert proto_proc.shutdown() == 0
    finally:
        proto_proc.proc.kill()

    assert finished["stopped"] == "error" and finished["llm_calls"] == 0
    frames = proto_proc.frames
    start = next(i for i, f in enumerate(frames)
                 if f.get("t") == "turn_started" and f.get("turn_id") == finished["turn_id"])
    end = next(i for i, f in enumerate(frames)
               if f.get("t") == "stop_points" and f.get("turn_id") == finished["turn_id"])
    turn_frames = frames[start:end + 1]
    assert [f["t"] for f in turn_frames if f["t"] != "activity"] == ["turn_started", "notice", "turn_finished", "stop_points"]
    assert any(f["t"] == "activity" and f.get("phase") == "requesting" for f in turn_frames)
    notice = next(f for f in turn_frames if f["t"] == "notice")
    assert notice["level"] == "error" and notice["code"] == "turn_failed"
    assert "gemini-3.7-flash-high" in notice["text"] and "400" in notice["text"]
    assert "已回滚" in notice["text"] and "重发" in notice["text"]

    ends = [json.loads(line) for p in (episode).glob("**/session*.jsonl")
            for line in p.read_text(encoding="utf-8").splitlines() if '"turn_end"' in line]
    assert ends and "gemini-3.7-flash-high" in (ends[-1].get("error") or "")


def test_tp3_tool_card_approve_and_reject_with_feedback(world, endpoint, tmp_path) -> None:
    """TP-3：工具卡批准 → 执行；拒绝附 feedback → tool 消息含反馈原文。"""
    root, episode = world
    endpoint.replies = [
        tool_call("test_slow", {"seconds": 0}, call_id="w1"),
        {"role": "assistant", "content": "好"},
    ]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "跑慢工具"})
        started = proto_proc.wait_for("turn_started")
        request = proto_proc.wait_for("request")
        assert request["kind"] == "tool_call" and request["feedback_allowed"] is True
        # §3.1：回合内的请求带本回合 turn_id（M9 实测此前恒为 null）
        assert request["turn_id"] == started["turn_id"]
        # §3.2 fields.danger 是卡片的危险标记值，不是终端提示符（M9 实测此前是「└─ 执行? [y/N]:」）
        assert request["fields"]["danger"] and not request["fields"]["danger"].startswith("└─")
        assert f"危险标记: {request['fields']['danger']}" in request["card_text"]
        proto_proc.send({"t": "answer", "request_id": request["request_id"],
                         "decision": "reject", "feedback": "这段先别写"})
        closed = proto_proc.wait_for("request_closed")
        assert closed["reason"] == "answered" and closed["decision"] == "reject"
        proto_proc.wait_for("turn_finished")
        proto_proc.shutdown()
    finally:
        assert proto_proc.finish() == 0

    fed = endpoint.requests[1]["messages"][-1]["content"]
    assert "这段先别写" in fed, "拒因反馈要原文回喂"
    tools = [f for f in proto_proc.frames if f.get("t") == "tool"]
    assert [f["phase"] for f in tools] == ["start", "end"]
    # S9-R1 + D176：键集合**恰为** §3.1 的 8 个 + 信封 + D176 条件键（args 始终透传，人类拒绝 end 帧带 verdict/result_meta/result_preview）
    want_start = {"v", "seq", "sid", "t", "turn_id", "phase", "index", "name", "summary", "ok",
                  "observation", "duplicate", "args"}
    want_end = want_start | {"verdict", "result_meta", "result_preview"}
    assert [set(f) for f in tools] == [want_start, want_end]
    assert tools[0]["summary"] and tools[0]["duplicate"] is False
    assert tools[0]["args"] == {"seconds": 0}
    assert (tools[0]["ok"], tools[0]["observation"]) == (None, None)
    assert tools[1]["summary"] == tools[0]["summary"]
    assert tools[1]["args"] == {"seconds": 0}
    assert tools[1]["verdict"] == "已拒绝" and tools[1]["result_meta"] == "已拒绝"
    assert "这段先别写" in tools[1]["result_preview"]
    assert tools[1]["ok"] is False and "这段先别写" in tools[1]["observation"]
    # observation 逐字节等于 session.jsonl 中对应 tool 消息的 content（Spec 10 §7.1 对 S9-R1 的要求）
    records = [json.loads(line) for line in (episode / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    tool_msgs = [r["message"]["content"] for r in records
                 if r.get("k") == "msg" and r["message"].get("role") == "tool"]
    assert tool_msgs == [tools[1]["observation"]]


def test_tp3b_tool_card_approve_runs_the_tool(world, endpoint, tmp_path) -> None:
    """TP-3（批准那一半）：执行成功 → tool 帧 ok 为真、observation 为 null。"""
    root, episode = world
    endpoint.replies = [tool_call("test_slow", {"seconds": 0}), {"role": "assistant", "content": "好"}]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "跑慢工具"})
        request = proto_proc.wait_for("request")
        proto_proc.send({"t": "answer", "request_id": request["request_id"],
                         "decision": "approve", "feedback": None})
        proto_proc.wait_for("turn_finished")
        proto_proc.shutdown()
    finally:
        assert proto_proc.finish() == 0
    end = [f for f in proto_proc.frames if f.get("t") == "tool" and f["phase"] == "end"][0]
    assert end["ok"] is True and end["observation"] is None


# ---------------------------------------------------------------------------
# TP-4 / TP-4b：interrupt
# ---------------------------------------------------------------------------


def test_tp4_interrupt_matches_turn_id(world, endpoint, tmp_path) -> None:
    """TP-4：正确 turn_id 的 interrupt → 2 s 内 interrupted 且收尾带 tool_choice:"none"；错的 → E_STALE。"""
    root, episode = world
    endpoint.replies = [tool_call("test_slow", {"seconds": 0}), {"role": "assistant", "content": "收尾"}]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "先慢慢来"})
        started = proto_proc.wait_for("turn_started")
        proto_proc.send({"t": "interrupt", "turn_id": "deadbeef"})
        stale = proto_proc.wait_for("error")
        assert stale["code"] == "E_STALE"

        # 真的中断：让模型阻塞在第二次请求上不好构造，改用「等卡时中断」
        request = proto_proc.wait_for("request")
        began = time.time()
        proto_proc.send({"t": "interrupt", "turn_id": started["turn_id"]})
        finished = proto_proc.wait_for("turn_finished", timeout=10)
        assert time.time() - began < 5, "中断必须 2 s 量级内浮出"
        assert finished["stopped"] == "interrupted"
        assert finished["wrapup"] == "ok"
        assert request["request_id"]  # 卡确实出现过
        proto_proc.shutdown()
    finally:
        assert proto_proc.finish() == 0
    assert endpoint.requests[-1]["tool_choice"] == "none", "收尾调用必须带 tool_choice:none"


def test_tp4d_interrupt_survives_inherited_sigint_ignore(world, endpoint, tmp_path) -> None:
    """TP-4d（N40）：以 SIGINT=SIG_IGN 继承启动（非交互 shell 的 `&` 后台进程就是这样）→
    等卡时中断仍 2 s 量级内 interrupted。

    Python 启动时见 SIGINT 已是 SIG_IGN 就不装默认处理器，`pthread_kill(SIGINT)` 被内核丢弃，
    回合停不下——D31 负载复现时 TP-4 24/24 红。
    """
    root, _episode = world
    endpoint.replies = [tool_call("test_slow", {"seconds": 0}), {"role": "assistant", "content": "收尾"}]
    # SIG_IGN 跨 exec 继承：只在 Popen 这一刻让父进程忽略，随即恢复
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    finally:
        signal.signal(signal.SIGINT, previous)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "先慢慢来"})
        started = proto_proc.wait_for("turn_started")
        proto_proc.wait_for("request")
        began = time.time()
        proto_proc.send({"t": "interrupt", "turn_id": started["turn_id"]})
        finished = proto_proc.wait_for("turn_finished", timeout=10)
        assert time.time() - began < 5, "中断必须 2 s 量级内浮出"
        assert finished["stopped"] == "interrupted"
        proto_proc.shutdown()
        assert proto_proc.finish() == 0
    finally:
        proto_proc.proc.kill()


def test_tp4b_idle_interrupt_is_notice_not_exit(world, endpoint, tmp_path) -> None:
    """TP-4b：空闲时进程收 SIGINT → 进程存活、发 notice（不退出）。"""
    root, episode = world
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        os.kill(proto_proc.proc.pid, signal.SIGINT)
        # 空闲态的 SIGINT：main 循环不在回合里，Python 默认处理器打断的是 reader/main 的等待
        time.sleep(1.0)
        proto_proc.send({"t": "user_message", "text": "还在吗"})
        proto_proc.wait_for("turn_started", timeout=20)
        proto_proc.wait_for("turn_finished", timeout=30)
        proto_proc.shutdown()
        assert proto_proc.finish() == 0, "空闲时的一次 SIGINT 不该弄死进程"
    finally:
        proto_proc.proc.kill()


def test_d80_首轮正常结束后后台起名_发帧落盘_请求不带工具_不进会话记录(world, endpoint, tmp_path) -> None:
    """D80 R1：真实协议进程。首轮 done → 后台起名请求（无 tools、系统提示是起名提示）→ session_title 帧 + 标题文件；
    第二轮不再起名；起名请求不占主循环的请求序号（假端点另记），会话记录里也没有它。"""
    root, episode = world
    endpoint.replies = [{"role": "assistant", "content": "先聊聊"}, {"role": "assistant", "content": "再聊聊"}]
    endpoint.title_reply = "「聊杂谈选题」"
    proto_proc = Protocol(root, endpoint, episode=str(episode), tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "想做一期杂谈"})
        proto_proc.wait_for("turn_finished")
        frame = proto_proc.wait_for("session_title", timeout=20)
        assert (frame["title"], frame["source"], frame["sid"]) == ("聊杂谈选题", "generated", frame["sid"])
        proto_proc.send({"t": "user_message", "text": "换个角度"})
        proto_proc.wait_for("turn_finished")
        proto_proc.shutdown()
    finally:
        proto_proc.proc.kill()
    assert len(endpoint.title_requests) == 1
    req = endpoint.title_requests[0]
    assert "tools" not in req and req["model"] == "mock"  # 没配轻档：light 回落主模型（Q1）
    assert "想做一期杂谈" in req["messages"][1]["content"] and "先聊聊" in req["messages"][1]["content"]
    assert len(endpoint.requests) == 2  # 主循环两轮各一次，起名请求不混进来
    from pipeline.agent import session_titles

    assert session_titles.load(episode)[frame["sid"]]["title"] == "聊杂谈选题"
    assert "聊杂谈选题" not in (episode / "session.jsonl").read_text(encoding="utf-8")
    assert [f for f in proto_proc.frames if f["t"] == "session_title"] == [frame]


@pytest.mark.parametrize("how", ["sigterm", "shutdown"])
def test_tp4c_idle_shutdown_sends_no_interrupt_notice(world, endpoint, tmp_path, how) -> None:
    """TP-4c（N33）：跑过一轮后空闲关停 → 关停段只有 bye、退 0，不冒「空闲态收到中断」notice。

    实测触发源是**空闲时的 SIGTERM**：`_on_term` 无条件打中断，落进主循环的 MUT-31 空闲分支。
    shutdown 帧这一支本就不打中断，一并钉住。
    """
    root, _episode = world
    endpoint.replies = [{"role": "assistant", "content": "先聊聊"}]
    proto_proc = Protocol(root, endpoint, episode="--idea", tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "想做一期杂谈", "rid": "i1"})
        proto_proc.wait_for("turn_finished")
        proto_proc.wait_for("stop_points")
        time.sleep(0.3)
        mark = len(proto_proc.frames)
        if how == "sigterm":
            os.kill(proto_proc.proc.pid, signal.SIGTERM)
        else:
            proto_proc.send({"t": "shutdown"})
        assert proto_proc.finish() == 0
        proto_proc.drain(1.0)
        # D80：首轮结束后的后台起名可能晚到（session_title 帧异步、时刻不定），不属本用例所测，过滤掉
        tail = [f for f in proto_proc.frames[mark:] if f["t"] != "session_title"]
        assert [(f["t"], f.get("reason")) for f in tail] == [("bye", "shutdown")]
    finally:
        proto_proc.proc.kill()


def test_tp4c_idle_sigint_still_notices(world, endpoint, tmp_path) -> None:
    """TP-4c 对照组：未关停时的空闲 SIGINT 仍发 interrupt_ignored、进程存活（MUT-31 语义不变）。"""
    root, _episode = world
    endpoint.replies = [{"role": "assistant", "content": "先聊聊"}]
    proto_proc = Protocol(root, endpoint, episode="--idea", tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "想做一期杂谈", "rid": "i1"})
        proto_proc.wait_for("turn_finished")
        proto_proc.wait_for("stop_points")
        time.sleep(0.3)
        mark = len(proto_proc.frames)
        os.kill(proto_proc.proc.pid, signal.SIGINT)
        end = time.time() + 5
        while time.time() < end and not any(f.get("code") == "interrupt_ignored" for f in proto_proc.frames[mark:]):
            with contextlib.suppress(queue.Empty):
                proto_proc.next_frame(timeout=0.2)
        assert [f.get("code") for f in proto_proc.frames[mark:] if f.get("t") == "notice"] == ["interrupt_ignored"]
        assert proto_proc.proc.poll() is None
        proto_proc.shutdown()
        assert proto_proc.finish() == 0
    finally:
        proto_proc.proc.kill()


# ---------------------------------------------------------------------------
# TP-5 / TP-6 / TP-7：EOF 与错误码
# ---------------------------------------------------------------------------


_ENVELOPE = {"v", "seq", "sid", "t", "rid"}


def test_tp5_eof_while_waiting_voids_and_exits_zero(world, endpoint, tmp_path) -> None:
    """TP-5：等答复时关闭 stdin → 请求作废、工具未执行、退出 0、全程无批准。"""
    root, episode = world
    endpoint.replies = [tool_call("test_slow", {"seconds": 0}), {"role": "assistant", "content": "收尾"}]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "跑慢工具"})
        proto_proc.wait_for("request")
        proto_proc.close_input()
        closed = proto_proc.wait_for("request_closed", timeout=20)
        assert closed["reason"] == "voided"
        # §3.1 键集（D36）：作废帧也必须带 decision（null）、不带表外键——否则 host 判 malformed 丢帧
        assert set(closed) - _ENVELOPE == {"request_id", "reason", "decision"}, closed
        assert closed["decision"] is None
        rc = proto_proc.finish(timeout=30)
        proto_proc.drain(1.0)
    finally:
        proto_proc.proc.kill()
    assert rc == 0
    assert proto_proc.frames[-1]["t"] == "bye" and proto_proc.frames[-1]["reason"] == "eof"
    assert "slept" not in json.dumps(endpoint.requests[-1]["messages"], ensure_ascii=False)
    # §2.8「中断当前回合 → 收尾 → 写 turn_end」：盘上的顺序是 voided 关闭 → turn_end（D33）
    records = [json.loads(line) for line in (episode / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    kinds = [(r.get("k"), r.get("reason") or r.get("stopped")) for r in records
             if r.get("k") in ("request_closed", "turn_end")]
    assert kinds == [("request_closed", "voided"), ("turn_end", "interrupted")], kinds


def test_tp5c_eof_while_tool_runs_stops_turn(world, endpoint, tmp_path) -> None:
    """TP-5c（D33）：工具执行中 stdin EOF → 中断当前回合（不等工具跑完）、turn_end{interrupted}、退 0。

    TP-5 的挂起请求会自己轮询 eof 旗标作废，测不到「EOF 必须打中断」——得让 EOF 落在执行中。
    """
    root, episode = world
    endpoint.replies = [tool_call("test_slow", {"seconds": 120}), {"role": "assistant", "content": "收尾"}]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "跑慢工具"})
        request = proto_proc.wait_for("request")
        proto_proc.send({"t": "answer", "request_id": request["request_id"], "decision": "approve",
                         "feedback": None})
        answered = proto_proc.wait_for("request_closed")
        assert answered["reason"] == "answered"
        assert set(answered) - _ENVELOPE == {"request_id", "reason", "decision"}, answered
        proto_proc.close_input()
        finished = proto_proc.wait_for("turn_finished", timeout=30)
        rc = proto_proc.finish(timeout=10)
        proto_proc.drain(0.5)
    finally:
        proto_proc.proc.kill()
    assert finished["stopped"] == "interrupted", finished
    assert rc == 0
    assert proto_proc.frames[-1]["t"] == "bye" and proto_proc.frames[-1]["reason"] == "eof"
    records = [json.loads(line) for line in (episode / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["stopped"] for r in records if r.get("k") == "turn_end"] == ["interrupted"]


def test_tp5b_eof_while_idle_exits_zero(world, endpoint, tmp_path) -> None:
    """TP-5b（D33）：空闲时 stdin EOF → 限时内发 bye{eof} 退 0、释放租约。

    M9 打包版实测：此前 EOF 只打中断不唤醒主循环，空闲会话读过 EOF 后永不退出，
    host/app 意外死亡后留下租约指向已删目录的孤儿进程。
    """
    root, episode = world
    endpoint.replies = [{"role": "assistant", "content": "好"}]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        # 先跑完一轮再 EOF：覆盖「回合结束后回到空闲」这条最常见的现场
        proto_proc.send({"t": "user_message", "text": "在吗"})
        proto_proc.wait_for("turn_finished", timeout=30)
        proto_proc.wait_for("stop_points", timeout=10)
        proto_proc.close_input()
        rc = proto_proc.finish(timeout=10)
        proto_proc.drain(0.5)
    finally:
        proto_proc.proc.kill()
    assert rc == 0, f"空闲 EOF 后 10 s 内必须退出 0（rc={rc}）"
    assert proto_proc.frames[-1] == {**proto_proc.frames[-1], "t": "bye", "reason": "eof"}
    # 空闲 EOF 不是「空闲中断」：不许多出一条 notice（不打中断就不会有）
    tail = proto_proc.kinds()[proto_proc.kinds().index("turn_finished"):]
    assert "notice" not in tail, tail
    # 租约已释放：同一期能立刻再起一个协议进程
    second = Protocol(root, endpoint, tmp=tmp_path / "second")
    try:
        second.wait_for_ready(timeout=30)
        assert second.shutdown() == 0
    finally:
        second.proc.kill()


def test_tp6_busy_and_bad_frames(world, endpoint, tmp_path) -> None:
    """TP-6：回合中再发 user_message → 排队回 queued（D79 起不再 E_BUSY），这批工具跑完后作为 user 消息送达
    下一次请求；回合中的命令仍 E_BUSY；多键帧 → E_BAD_REQUEST；进程存活。

    D31：「回合中」必须由条件保证，不能赌时序。旧写法连发「甲」「乙」两条，假端点秒回，
    测试进程若在两次 send 之间被抢占（全量负载下），「甲」已跑完、「乙」开了第二轮，
    收不到 E_BUSY（注入 0.3 s 间隔即必现）。现让「甲」停在人审卡上——卡未答复，回合必在进行中。
    """
    root, episode = world
    endpoint.replies = [tool_call("test_slow", {"seconds": 0}), {"role": "assistant", "content": "好"}]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "甲"})
        proto_proc.wait_for("turn_started")
        request = proto_proc.wait_for("request")  # 回合停在卡上：此刻必在进行中
        proto_proc.send({"t": "user_message", "text": "乙"})
        queued = proto_proc.wait_for("queued")
        assert queued["text"] == "乙", queued
        proto_proc.send({"t": "command", "name": "compact", "arg": None})
        busy = proto_proc.wait_for("error")
        assert busy["code"] == "E_BUSY", busy
        proto_proc.send({"t": "user_message", "text": "丙", "extra": 1})
        proto_proc.send_raw("{ 这不是 json }\n")
        codes = [proto_proc.wait_for("error")["code"] for _ in range(2)]
        assert codes == ["E_BAD_REQUEST", "E_BAD_REQUEST"], codes
        proto_proc.send({"t": "answer", "request_id": request["request_id"],
                         "decision": "approve", "feedback": None})
        delivered = proto_proc.wait_for("steer_delivered")
        assert delivered["ids"] == [queued["id"]], delivered
        proto_proc.wait_for("turn_finished")
        last = endpoint.requests[-1]["messages"][-1]
        assert last["role"] == "user" and last["content"] == "乙", "排队消息排在工具结果之后送达"
        assert "_ava_steer" not in last, "内部标记不进请求体"
        proto_proc.send({"t": "user_message", "text": "丁"})
        proto_proc.wait_for("turn_started")  # 第二个 turn_started：进程存活、能开新回合
        proto_proc.shutdown()
    finally:
        assert proto_proc.finish() == 0
    user_texts = [m.get("content") for req in endpoint.requests for m in req.get("messages", [])
                  if m.get("role") == "user"]
    assert "乙" in user_texts, "排队消息进入对话（D79）"
    assert "丙" not in user_texts, "被拒的帧不得进入对话"


def test_tp6b_inbound_frames_require_v_1(world, endpoint, tmp_path) -> None:
    """TP-6b（M9）：§3.1 公共键 `v` 对入站同样必需——缺 v、v:2、v:true 一律 E_BAD_REQUEST 且带回 rid，
    不开回合；带 v:1 的同一帧正常开回合。

    M9 真实联调实测：host 按 spec 带 v、core 却把它当多余键拒收，桌面端对真实 core 一条消息都发不进去；
    两侧测试各写各的期望、各自全绿。这条用例用原始行（send_raw）绕开会自动补 v 的 send()，直接钉住 core 侧。
    """
    root, episode = world
    endpoint.replies = [{"role": "assistant", "content": "好"}]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        for bad in ({}, {"v": 2}, {"v": True}):
            frame = {**bad, "t": "user_message", "text": "甲", "rid": "rv"}
            proto_proc.send_raw(json.dumps(frame, ensure_ascii=False) + "\n")
            err = proto_proc.wait_for("error")
            assert (err["code"], err.get("rid")) == ("E_BAD_REQUEST", "rv"), err
        assert endpoint.requests == []
        proto_proc.send_raw(json.dumps({"v": 1, "t": "user_message", "text": "甲", "rid": "ok"}, ensure_ascii=False) + "\n")
        assert proto_proc.wait_for("turn_started")["rid"] == "ok"
        proto_proc.wait_for("turn_finished")
        proto_proc.shutdown()
    finally:
        assert proto_proc.finish() == 0


def test_tp7_unknown_closed_and_wrong_decision(world, endpoint, tmp_path) -> None:
    """TP-7：未知请求号 / 已关闭请求 / 对检查点答 approve → 三种错误码。"""
    root, episode = world
    endpoint.replies = [tool_call("test_slow", {"seconds": 0}), {"role": "assistant", "content": "好"}]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "跑慢工具"})
        request = proto_proc.wait_for("request")
        proto_proc.send({"t": "answer", "request_id": "nope", "decision": "approve", "feedback": None})
        assert proto_proc.wait_for("error")["code"] == "E_UNKNOWN_REQUEST"

        proto_proc.send({"t": "answer", "request_id": request["request_id"],
                         "decision": "continue", "feedback": None})
        bad = proto_proc.wait_for("error")
        assert bad["code"] == "E_BAD_REQUEST", "decision 必须在 options 里"

        proto_proc.send({"t": "answer", "request_id": request["request_id"],
                         "decision": "approve", "feedback": None})
        proto_proc.wait_for("request_closed")
        proto_proc.send({"t": "answer", "request_id": request["request_id"],
                         "decision": "approve", "feedback": None})
        closed = proto_proc.wait_for("error")
        assert closed["code"] == "E_REQUEST_CLOSED", "重复答复已关闭的号：必须是这个码，不是「没见过」"
        proto_proc.shutdown()
    finally:
        assert proto_proc.finish() == 0


# ---------------------------------------------------------------------------
# TP-9：期租约
# ---------------------------------------------------------------------------


def test_tp9_same_sid_second_protocol_process_exits_3(world, endpoint, tmp_path) -> None:
    """D157（原 TP-9）：多会话下同期第二个**新**进程照常起（不再整期排他）；同 sid 的第二个
    `--continue` 进程才在 ready 前以 E_SESSION_LOCKED 退出 3。

    要让第一进程真的占住 sid，得让它先跑过一个回合（_open_session 里 claim_sid）；
    只发 ready 时它还没 sid，`--continue <sid>` 才能撞上 presence。
    """
    root, episode = world
    first = Protocol(root, endpoint, tmp=tmp_path / "a")
    try:
        first.wait_for_ready()
        endpoint.replies = [{"role": "assistant", "content": "好"}]
        first.send({"t": "user_message", "text": "占住 sid"})
        first.wait_for("turn_finished", timeout=20)
        # sid 从任一帧上取（session_start 之后 writer.sid_source 就活了）
        sids = [f.get("sid") for f in first.frames if f.get("sid")]
        assert sids, "跑过一个回合后帧上应有 sid"
        sid = sids[-1]
        second = Protocol(root, endpoint, extra=["--continue", sid], tmp=tmp_path / "b")
        try:
            err = second.wait_for("error", timeout=20)
            assert err["code"] == "E_SESSION_LOCKED"
            assert "ready" not in second.kinds(), "同一 sid 已有活进程就不许发 ready"
            assert second.finish(timeout=20) == 3
        finally:
            second.proc.kill()
        # 同期另一个**新**进程并行起来：多会话并存（D157 的方向 B）
        other = Protocol(root, endpoint, tmp=tmp_path / "c")
        try:
            assert other.wait_for_ready(timeout=20)["t"] == "ready"
        finally:
            other.proc.kill()
        first.shutdown()
    finally:
        first.proc.kill()


# ---------------------------------------------------------------------------
# TP-12 / TP-15：stop_points
# ---------------------------------------------------------------------------


def test_tp12_tp15_stop_points_frames(world, endpoint, tmp_path) -> None:
    """TP-12/TP-15：对象键集合精确等于 §3.1；每回合恰好一帧、带本回合 turn_id、可空。

    夹具**必须**造出挂起的停机点：没有它 `items` 恒为空集，键集合断言一个元素都遍历
    不到，变异加上 `mtime_ns` 也照样红不了（MUT-32 就这么漏的）。
    """
    root, episode = world
    expected = {"approval_id", "type", "created_at", "artifacts", "options", "note", "answer_via"}
    endpoint.replies = [{"role": "assistant", "content": "好"}]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path, env={"AVA_PROTO_STOP_POINT": "1"})
    try:
        ready = proto_proc.wait_for_ready()
        assert set(ready) == {
            "v", "seq", "sid", "t", "episode", "scope", "continue_status", "llm", "degrade_reason",
            "code_freeze_ok", "history_count", "session_bytes", "other_sessions",
            "resume_prompt_tokens", "resume_prompt_chars", "context_window",
            "session_kind", "project",  # D81：会话类型与所属企划
            "model", "reasoning_effort", "model_source", "effort_source",  # D91：本会话模型
        }
        first = [f for f in proto_proc.frames if f.get("t") == "stop_points" and not f.get("turn_id")][0]
        assert len(first["items"]) == 1, "世界里必须有挂起停机点，否则下面的键集合断言是空转"

        for _ in range(2):
            proto_proc.send({"t": "user_message", "text": "在吗"})
            finished = proto_proc.wait_for("turn_finished")
            stop = proto_proc.wait_for("stop_points")
            assert stop["turn_id"] == finished["turn_id"]
            assert len(stop["items"]) == 1
        proto_proc.shutdown()
    finally:
        assert proto_proc.finish() == 0

    stops = [f for f in proto_proc.frames if f.get("t") == "stop_points"]
    assert len(stops) == 3, "ready 一帧 + 每回合各一帧"
    items = [item for frame in stops for item in frame["items"]]
    assert len(items) == 3, "每帧各带一个停机点"
    assert all(set(item) == expected for item in items), items
    assert stops[0]["turn_id"] is None and all(f["turn_id"] for f in stops[1:])


# ---------------------------------------------------------------------------
# TP-8：崩溃恢复
# ---------------------------------------------------------------------------


def test_tp8_sigkill_then_continue_resumes_with_history(world, endpoint, tmp_path) -> None:
    """TP-8：等卡时 SIGKILL → `--continue` → resumed、history 帧按 origin 标 role、假端点接受。"""
    root, episode = world
    endpoint.replies = [tool_call("test_slow", {"seconds": 0}), {"role": "assistant", "content": "好"}]
    first = Protocol(root, endpoint, tmp=tmp_path / "a")
    try:
        first.wait_for_ready()
        first.send({"t": "user_message", "text": "跑慢工具"})
        first.wait_for("request")
        os.kill(first.proc.pid, signal.SIGKILL)
        first.finish(timeout=10)
    finally:
        first.proc.kill()
    assert (episode / "session.jsonl").exists()

    second = Protocol(root, endpoint, extra=["--continue"], tmp=tmp_path / "b")
    try:
        ready = second.wait_for_ready()
        assert ready["continue_status"] == "resumed"
        assert ready["history_count"] >= 1
        history = [f for f in second.frames if f.get("t") == "history"]
        assert history and {f["role"] for f in history} <= {"user", "assistant", "tool", "system_note", "thinking", "turn_end"}
        second.send({"t": "user_message", "text": "继续"})
        second.wait_for("turn_finished", timeout=60)
        second.shutdown()
    finally:
        second.proc.kill()
    assert endpoint.bad_pairings == 0, "修复后的历史必须过配对校验（不是 400）"


def test_d64_continue_carries_last_context_reading(world, endpoint, tmp_path) -> None:
    """D64：继续会话的 ready 帧带回上次 turn_end 测得的读数；新会话两项为 None。"""
    root, _episode = world
    endpoint.usage = {"prompt_tokens": 4321, "completion_tokens": 5, "total_tokens": 4326}
    first = Protocol(root, endpoint, tmp=tmp_path / "a")
    try:
        ready = first.wait_for_ready()
        assert ready["resume_prompt_tokens"] is None and ready["resume_prompt_chars"] is None
        first.send({"t": "user_message", "text": "在吗"})
        finished = first.wait_for("turn_finished", timeout=60)
        assert finished["prompt_tokens"] == 4321
        first.shutdown()
    finally:
        first.proc.kill()

    second = Protocol(root, endpoint, extra=["--continue"], tmp=tmp_path / "b")
    try:
        ready = second.wait_for_ready()
        assert ready["continue_status"] == "resumed"
        assert ready["resume_prompt_tokens"] == 4321
        assert ready["resume_prompt_chars"] == finished["prompt_chars"] > 0
        second.shutdown()
    finally:
        second.proc.kill()


def test_tp8b_continue_replays_tool_records(world, endpoint, tmp_path) -> None:
    """TP-8b（N48）：含已执行工具结果（tool 角色记录）的会话 --continue 恢复时，
    _send_history 重放 tool 记录不崩（修复前必 NameError 退 1），ok/obs 映射正确。

    TP-8 的场景（等卡时被杀）不一定产生 tool 记录，这个洞因此藏了整场二期。
    """
    root, episode = world
    endpoint.replies = [tool_call("test_slow", {"seconds": 0}), {"role": "assistant", "content": "好"}]
    first = Protocol(root, endpoint, tmp=tmp_path / "a")
    try:
        first.wait_for_ready()
        first.send({"t": "user_message", "text": "跑慢工具"})
        request = first.wait_for("request")
        first.send({"t": "answer", "request_id": request["request_id"],
                    "decision": "approve", "feedback": None})
        first.wait_for("turn_finished")
        first.shutdown()
        assert first.finish() == 0
    finally:
        first.proc.kill()
    # 前提自检：确有 tool 角色记录进盘（没有则本用例打不到那条路径）
    records = [json.loads(line)
               for line in (episode / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(r.get("k") == "msg" and r["message"].get("role") == "tool" for r in records)

    second = Protocol(root, endpoint, extra=["--continue"], tmp=tmp_path / "b")
    try:
        ready = second.wait_for_ready()
        assert ready["continue_status"] == "resumed"
        history = [f for f in second.frames if f.get("t") == "history"]
        tools = [f for f in history if f["role"] == "tool"]
        assert tools, "恢复的历史必须含 tool 帧"
        # 成功工具：ok=True、text 置空（observation 不回放，§3.1）
        assert all(f["ok"] is True and f["text"] == "" for f in tools)
        second.shutdown()
        assert second.finish() == 0
    finally:
        second.proc.kill()


# ---------------------------------------------------------------------------
# TP-10：memory_ack
# ---------------------------------------------------------------------------


def test_tp10_memory_ack_command(world, endpoint, tmp_path) -> None:
    """TP-10：`memory_ack` 命令 → `command_result` 带 ack 原文；无待确认时 ok=False 也如实回传。"""
    root, episode = world
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "command", "name": "memory_ack", "arg": None, "rid": "m1"})
        result = proto_proc.wait_for("command_result", timeout=30)
        assert result["name"] == "memory_ack"
        assert result["rid"] == "m1"
        assert isinstance(result["text"], str)
        proto_proc.shutdown()
    finally:
        assert proto_proc.finish() == 0


# ---------------------------------------------------------------------------
# TP-11：SIGTERM
# ---------------------------------------------------------------------------


def test_tp11_sigterm_skips_wrapup_and_exits_zero(world, endpoint, tmp_path) -> None:
    """TP-11：回合中 SIGTERM → wrapup == "skipped"、退出 0。"""
    root, episode = world
    endpoint.replies = [{"role": "assistant", "content": "好"}]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "甲"})
        proto_proc.wait_for("turn_started")
        os.kill(proto_proc.proc.pid, signal.SIGTERM)
        finished = proto_proc.wait_for("turn_finished", timeout=30)
        assert finished["stopped"] == "interrupted"
        assert finished["wrapup"] == "skipped"
        rc = proto_proc.finish(timeout=20)
    finally:
        proto_proc.proc.kill()
    assert rc == 0


# ---------------------------------------------------------------------------
# TP-13：job 子进程读 stdin
# ---------------------------------------------------------------------------


def test_tp13_job_child_gets_eof_and_frames_still_processed(world, endpoint, tmp_path) -> None:
    """TP-13：真子进程读 stdin 得 EOF（fd 0 已换成 /dev/null）；同时 host 的帧照常被处理（D79 起回 queued）。

    不能用进程内的假工具：那样根本没有读 stdin 的子进程，fd 0 一个字都没测到（MUT-17 漏网）。
    """
    root, episode = world
    endpoint.replies = [tool_call("test_stdin_child", {"seconds": 5}), {"role": "assistant", "content": "好"}]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        proto_proc.wait_for_ready()
        proto_proc.send({"t": "user_message", "text": "跑读 stdin 的子进程"})
        request = proto_proc.wait_for("request", timeout=30)
        proto_proc.send({"t": "answer", "request_id": request["request_id"],
                         "decision": "approve", "feedback": None})
        proto_proc.send({"t": "user_message", "text": "抢话"})
        # D79：在途消息排队回 queued（此前是 E_BUSY）——子进程还在跑时回执就到，同样证明帧照常被处理
        queued = proto_proc.wait_for("queued", timeout=20)
        assert queued["text"] == "抢话"
        assert proto_proc.wait_for("steer_delivered", timeout=60)["ids"] == [queued["id"]]
        proto_proc.wait_for("turn_finished", timeout=60)
        proto_proc.shutdown()
    finally:
        assert proto_proc.finish() == 0
    # 0 = 立刻 EOF；-1 = 卡到超时；其他 = 把 host 的帧读走了
    payloads = [
        json.loads(m["content"])
        for req in endpoint.requests for m in req["messages"] if m.get("role") == "tool"
    ]
    assert payloads, "工具结果没进模型请求"
    assert payloads[-1]["result"]["stdin_bytes"] == 0, \
        f"子进程没拿到 EOF（-1 = 卡到超时）：{payloads[-1]}"


# ---------------------------------------------------------------------------
# TP-14：大帧与写线程
# ---------------------------------------------------------------------------


def test_tp14_large_frame_survives_interrupt(tmp_path: Path) -> None:
    """TP-14：读端慢速读取时发大帧（≥400 KB），写出途中从**另一个线程**插入第二帧
    → 每行都能解析，没有残帧。

    不赌时长：读端收到两帧才收工（之前靠 `sleep(1.0)`，全量套件下机器一忙就读不完，
    给出假的「已杀死」）。
    """
    read_fd, write_fd = os.pipe()
    writer = proto.FrameWriter(write_fd)
    big = "汉" * 400_000
    done = threading.Event()
    state: dict = {}

    def reader() -> None:
        collected = b""
        try:
            while collected.count(b"\n") < 2:
                chunk = os.read(read_fd, 65536)
                if not chunk:
                    break
                collected += chunk
                time.sleep(0.05)  # 故意慢读：把「写出途中」那个窗口撑开
            state["collected"] = collected
        except BaseException as exc:  # noqa: BLE001 - 线程里的异常必须带回主线程，否则假绿
            state["error"] = exc
        finally:
            done.set()

    def kick() -> None:
        time.sleep(0.1)
        writer.send({"t": "bye", "reason": "test"})  # 与主线程的写入并发

    threading.Thread(target=reader, daemon=True).start()
    writer.send({"t": "log", "stream": "stdout", "text": big})
    kicker = threading.Thread(target=kick, daemon=True)
    kicker.start()
    assert done.wait(15.0), "读端没在两帧内收齐（writer 是不是把残帧写出来了？）"
    kicker.join(5.0)
    writer.close()
    os.close(read_fd)

    assert "error" not in state, f"读端异常：{state.get('error')!r}"
    lines = state["collected"].split(b"\n")
    assert lines[-1] == b"", "最后一行为空 = 没有残帧"
    for line in lines[:-1]:
        json.loads(line.decode("utf-8"))
    assert len(lines) - 1 == 2, "两帧都必须整帧到达（写线程整帧写出）"


def test_tp14b_frames_are_written_by_writer_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """TP-14b：帧只由 `proto-writer` 线程写出，主线程只入队（MUT-38 的确定性杀手）。

    为什么另立一条（2026-09-27 M3 收口）：TP-14 **结构上**杀不掉 MUT-38——它的 kicker 在
    `send()` 返回之后才启动，而变异体里 `send()` 是同步写，"并发插入第二帧" 发生时大帧早已
    写完，根本没有并发写者（实测 0/3 红；逐字复刻测试体 6/6 绿）。这里不断言时长，只断言
    **写者身份**：变异后是主线程调 `os.write`，当场红。
    """
    read_fd, write_fd = os.pipe()
    writer = proto.FrameWriter(write_fd)
    real_write = os.write
    writers: list[str] = []

    def spy(fd: int, data: bytes) -> int:
        if fd == write_fd:                      # 只记本测试的 fd，不吃 pytest 自己的写
            writers.append(threading.current_thread().name)
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", spy)
    try:
        writer.send({"t": "log", "stream": "stdout", "text": "x" * 200})
        collected = b""
        while b"\n" not in collected:          # 等事实（字节到达），不看时长
            chunk = os.read(read_fd, 4096)
            assert chunk, "写线程没有写出任何字节"
            collected += chunk
    finally:
        monkeypatch.undo()
        writer.close()
        os.close(read_fd)

    assert writers, "没有任何写出调用到达"
    assert set(writers) == {"proto-writer"}, (
        f"帧由 {sorted(set(writers))} 写出；主线程自己写 fd 就是 MUT-38（写线程形同虚设）"
    )


# ---------------------------------------------------------------------------
# TP-16（M9）：idea 会话开回合
# ---------------------------------------------------------------------------


def _tree(root: Path) -> list[tuple[str, int]]:
    return sorted((str(p.relative_to(root)), p.stat().st_size) for p in root.rglob("*") if p.is_file())


def test_tp16_idea_session_runs_turns_without_writing(world, endpoint, tmp_path) -> None:
    """TP-16：`--idea` 会话照常开回合（scope 固定 idea、无期目录；D43 后工具表为全量）。

    M9 真实联调实测：此前 core 对无期目录的 user_message 回 E_NO_EPISODE，§3.1 的错误表里没有它，
    桌面端「选题」对话（Spec 10 §2.5）因此一轮都开不了；终端 `ava idea` 走 cli.py 的另一条路，从未暴露。

    D42 / Spec 18 改写：「不落盘」→「只写库级 `data/_idea/session.jsonl`、期目录零产出」
    （MUT-62 的 error vs turn_started 之别不动）。
    """
    root, _episode = world
    endpoint.replies = [{"role": "assistant", "content": "先聊聊"}, {"role": "assistant", "content": "接着聊"}]
    before = _tree(root)
    proto_proc = Protocol(root, endpoint, episode="--idea", tmp=tmp_path)
    try:
        ready = proto_proc.wait_for_ready()  # 已消费 ready 那帧 stop_points（turn_id 为 null）
        assert ready["episode"] is None
        for n, text in enumerate(("想做一期杂谈", "换个角度"), start=1):
            proto_proc.send({"t": "user_message", "text": text, "rid": f"i{n}"})
            started = proto_proc.wait_for("turn_started")
            assert started["rid"] == f"i{n}"
            finished = proto_proc.wait_for("turn_finished")
            assert (finished["turn_id"], finished["stopped"]) == (started["turn_id"], "done")
            stops = proto_proc.wait_for("stop_points")
            assert (stops["items"], stops["turn_id"]) == ([], started["turn_id"])
        # D43 / Spec 17：单表全开——发给模型的工具表是全量（含子进程注册的测试工具），不再是 idea 4 件
        names = {t["function"]["name"] for t in endpoint.requests[0].get("tools") or []}
        assert {"read_artifact", "write_episode_file", "run_pipeline", "write_memory",
                "test_ping", "test_writer", "test_slow", "test_stdin_child"} <= names
        # 第二轮带着第一轮的历史（同一进程内的 messages 连续；D106 请求期给早期 0 工具助手回复前置来源标签）
        contents = [m.get("content") for m in endpoint.requests[1]["messages"]]
        assert "想做一期杂谈" in contents and any(
            isinstance(c, str) and c.endswith("先聊聊") for c in contents
        )
        proto_proc.shutdown()
    finally:
        assert proto_proc.finish() == 0
    # 唯一新增的就是库级选题记录（D80 起另可有同目录 _agent/ 下的会话标题与其锁——后台线程，写没写完时刻不定）；
    # 期目录与其余一切零产出（Spec 18 §3.1）
    log = root / "data" / "_idea" / "session.jsonl"
    titles = {str((root / "data" / "_idea" / "_agent" / n).relative_to(root)) for n in ("session-titles.json", "session-titles.lock")}
    after = _tree(root)
    added = [path for path, _size in after if (path, _size) not in before]
    assert str(log.relative_to(root)) in added and set(added) <= {str(log.relative_to(root))} | titles
    assert [item for item in after if item[0] != str(log.relative_to(root)) and item[0] not in titles] == before
    users = [json.loads(line)["message"]["content"] for line in log.read_text(encoding="utf-8").splitlines()
             if json.loads(line).get("origin") == "user"]
    assert users == ["想做一期杂谈", "换个角度"]


def test_d45_continue_with_sid_resumes_non_latest_session(world, endpoint, tmp_path) -> None:
    """D45：桌面端会话列表「进入」= `--continue <完整 sid>`，可以回到不是最近的那个会话。"""
    root, episode = world
    endpoint.replies = [{"role": "assistant", "content": "好"}]
    sids = []
    for i, text in enumerate(["第一个会话", "第二个会话"]):
        proc = Protocol(root, endpoint, tmp=tmp_path / f"s{i}")
        try:
            proc.wait_for_ready()
            proc.send({"t": "user_message", "text": text})
            done = proc.wait_for("turn_finished", timeout=60)
            sids.append(done["sid"])
            proc.shutdown()
            assert proc.finish() == 0
        finally:
            proc.proc.kill()
    assert len(set(sids)) == 2

    third = Protocol(root, endpoint, extra=["--continue", sids[0]], tmp=tmp_path / "s2")
    try:
        ready = third.wait_for_ready()
        assert ready["continue_status"] == "resumed"
        assert ready["sid"] == sids[0]
        texts = [f["text"] for f in third.frames if f.get("t") == "history" and f["role"] == "user"]
        assert texts == ["第一个会话"]
        third.shutdown()
        assert third.finish() == 0
    finally:
        third.proc.kill()


def test_d62_compact_typed_in_composer_runs_as_a_turn(world, endpoint, tmp_path) -> None:
    """D62（人 2026-10-10）：对话框发 /compact 即压缩——走 turn_started → turn_finished{stopped: compacted}，
    「/compact」本身不进模型；ready 带读数分母 context_window（标称窗口）。真进程、真摘要器请求。"""
    root, episode = world
    (root / "config" / "agent" / "compact.json").write_text(json.dumps({
        "models": {"mock": {"window": 1000, "reliable_ratio": 1.0}},
    }), encoding="utf-8")
    endpoint.replies = [{"role": "assistant", "content": "答" * 100}] * 4 + [{"role": "assistant", "content": "摘要"}]
    proto_proc = Protocol(root, endpoint, tmp=tmp_path)
    try:
        ready = proto_proc.wait_for_ready()
        assert ready["context_window"] == 1000
        for i in range(4):
            proto_proc.send({"t": "user_message", "text": f"问题{i}"})
            proto_proc.wait_for("turn_finished", timeout=60)
        proto_proc.send({"t": "user_message", "text": "/compact"})
        finished = proto_proc.wait_for("turn_finished", timeout=60)
        assert finished["stopped"] == "compacted" and finished["compacted"] is True
        assert finished["context_window"] == 1000 and finished["prompt_tokens"] is None
        summarizer = endpoint.requests[-1]
        assert "上下文压缩" in summarizer["messages"][0]["content"] and "tools" not in summarizer
        assert not any("/compact" in str(m.get("content")) for r in endpoint.requests for m in r["messages"])
        records = [json.loads(line) for line in (episode / "session.jsonl").read_text(encoding="utf-8").splitlines()]
        assert any(r.get("k") == "compaction" for r in records)
        assert not any((r.get("message") or {}).get("content") == "/compact" for r in records)
        proto_proc.shutdown()
    finally:
        proto_proc.proc.kill()


def test_region_annotations_e2e_projection_persistence_and_history_restore(world, endpoint, tmp_path) -> None:
    """图片区域批注端到端：请求时投影多模态图、session.jsonl 绝不写 base64、--continue 还原批注、非法路径拒收不卡死。"""
    from PIL import Image

    root, episode = world
    cover = episode / "07-cover" / "edit-16x9.png"
    cover.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (1280, 720), "#224466").save(cover, "PNG")

    annots = [
        {
            "root": "episodes",
            "rel": f"{episode.name}/07-cover/edit-16x9.png",
            "x": 0.1, "y": 0.15, "w": 0.3, "h": 0.2,
            "comment": "主标题太靠上",
        },
        {
            "root": "episodes",
            "rel": f"{episode.name}/07-cover/edit-16x9.png",
            "x": 0.6, "y": 0.55, "w": 0.25, "h": 0.3,
            "comment": "人物边缘发虚",
        },
    ]
    endpoint.replies = [
        {"role": "assistant", "content": "已看到两处红框批注"},
        {"role": "assistant", "content": "第二轮确认"},
    ]
    proc = Protocol(root, endpoint, tmp=tmp_path / "p1")
    try:
        proc.wait_for_ready()
        # 1a. 语法非法路径（..）在 FrameReader._validate 层即被 E_BAD_REQUEST 拒收
        proc.send({
            "t": "user_message",
            "text": "",
            "annotations": [{**annots[0], "rel": "../outside.png"}],
            "rid": "bad-syntax",
        })
        err_syn = proc.wait_for("error", timeout=20)
        assert err_syn["code"] == "E_BAD_REQUEST" and err_syn.get("rid") == "bad-syntax"

        # 1b. 语法合法但磁盘/期目录边界失败的路径（真正进入 _run_turn 且 in_flight 已置 True），
        #     验证 resolve_annotations 失败后必须释放 in_flight，绝不锁死后续正常回合
        proc.send({
            "t": "user_message",
            "text": "这张图不存在",
            "annotations": [{**annots[0], "rel": f"{episode.name}/07-cover/missing.png"}],
            "rid": "bad-runtime",
        })
        err_rt = proc.wait_for("error", timeout=20)
        assert err_rt["code"] == "E_BAD_REQUEST" and err_rt.get("rid") == "bad-runtime"
        assert "不存在" in err_rt["message"]
        assert not any(f.get("t") == "turn_started" for f in proc.frames)

        # 1c. 超 255 字节多字节 UTF-8 路径段（86 汉字 = 258 字节）与循环软链：拒收不崩长驻进程
        (episode / "07-cover" / "loop1.png").symlink_to(episode / "07-cover" / "loop2.png")
        (episode / "07-cover" / "loop2.png").symlink_to(episode / "07-cover" / "loop1.png")
        proc.send({
            "t": "user_message",
            "text": "超长多字节段",
            "annotations": [{**annots[0], "rel": f"{episode.name}/{'测' * 86}.png"}],
            "rid": "bad-long",
        })
        err_long = proc.wait_for("error", timeout=20)
        assert err_long["code"] == "E_BAD_REQUEST" and err_long.get("rid") == "bad-long"

        proc.send({
            "t": "user_message",
            "text": "循环软链",
            "annotations": [{**annots[0], "rel": f"{episode.name}/07-cover/loop1.png"}],
            "rid": "bad-loop",
        })
        err_loop = proc.wait_for("error", timeout=20)
        assert err_loop["code"] == "E_BAD_REQUEST" and err_loop.get("rid") == "bad-loop"

        # 1d. 省略可选 rid 的外部 user_message 校验失败仍须遵守协议发 E_BAD_REQUEST（不得降级成 notice）
        proc.send({
            "t": "user_message",
            "text": "无 rid 缺失文件",
            "annotations": [{**annots[0], "rel": f"{episode.name}/07-cover/no-rid-missing.png"}],
        })
        err_no_rid = proc.wait_for("error", timeout=20)
        assert err_no_rid["code"] == "E_BAD_REQUEST" and "rid" not in err_no_rid

        # 1e. P0-3 防线：带引用或带批注的 `/login <密钥>` 必须在入站层直接拒收，不进模型也不落盘
        proc.send({
            "t": "user_message",
            "text": "[引用助手原文]\n> 原话\n\n[回复]\n/login sk-core-never-leak",
            "rid": "bad-login-quote",
        })
        err_lq = proc.wait_for("error", timeout=20)
        assert err_lq["code"] == "E_BAD_REQUEST" and err_lq.get("rid") == "bad-login-quote"

        proc.send({
            "t": "user_message",
            "text": "/login sk-core-annot-leak",
            "annotations": [annots[0]],
            "rid": "bad-login-annot",
        })
        err_la = proc.wait_for("error", timeout=20)
        assert err_la["code"] == "E_BAD_REQUEST" and err_la.get("rid") == "bad-login-annot"

        # 2. 合法批注（允许仅发批注、text 为空）→ 模型收到总览 + 2 局部裁切 = 3 张 image_url
        proc.send({"t": "user_message", "text": "", "annotations": annots, "rid": "ok-1"})
        done = proc.wait_for("turn_finished", timeout=60)
        assert done["stopped"] == "done"
        sid = done["sid"]
        req_msgs = endpoint.requests[0]["messages"]
        user_msg = req_msgs[-1]
        assert user_msg["role"] == "user" and isinstance(user_msg["content"], list)
        img_parts = [p for p in user_msg["content"] if isinstance(p, dict) and p.get("type") == "image_url"]
        assert len(img_parts) == 3

        # 3. 落盘 session.jsonl 绝不含 base64 图片字节与被拒 /login 密钥
        raw_log = (episode / "session.jsonl").read_text(encoding="utf-8")
        assert "base64" not in raw_log and "data:image/" not in raw_log
        assert "sk-core-never-leak" not in raw_log and "sk-core-annot-leak" not in raw_log

        proc.shutdown()
        assert proc.finish() == 0
    finally:
        proc.proc.kill()

    # 4. --continue 恢复会话：history(user) 还原 annotations 且不含 abs_path/sha256；第二轮不再重复附首轮图
    proc2 = Protocol(root, endpoint, extra=["--continue", sid], tmp=tmp_path / "p2")
    try:
        ready = proc2.wait_for_ready()
        assert ready["continue_status"] == "resumed"
        hist_users = [f for f in proc2.frames if f.get("t") == "history" and f.get("role") == "user"]
        assert len(hist_users) == 1
        assert hist_users[0]["text"] == ""
        assert hist_users[0]["annotations"] == annots
        assert all("abs_path" not in a and "sha256" not in a for a in hist_users[0]["annotations"])

        proc2.send({"t": "user_message", "text": "继续下一轮"})
        done2 = proc2.wait_for("turn_finished", timeout=60)
        assert done2["stopped"] == "done"
        second_req = endpoint.requests[1]["messages"]
        assert not any(
            isinstance(m.get("content"), list)
            and any(isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"])
            for m in second_req
        ), "历史回合的图片不得在后续回合重复投影"
        proc2.shutdown()
        assert proc2.finish() == 0
    finally:
        proc2.proc.kill()


def test_carry_and_steer_annotations_no_silent_drop_or_evaporation(tmp_path: Path, monkeypatch) -> None:
    """P0-3/P0-4/P0-7/P1-1/P1-2/P1-5/P1-7：carry 分批、shutdown 竞态、中断安全、部分失败历史回放均闭环。"""
    import queue
    import threading
    from types import SimpleNamespace
    from PIL import Image
    from pipeline.agent import protocol, vision

    repo = tmp_path / "repo"
    ep = repo / "data" / "episodes" / "ep1"
    (ep / "07-cover").mkdir(parents=True)
    Image.new("RGB", (100, 100), "#123456").save(ep / "07-cover" / "ok.png", "PNG")

    good_a = {"root": "episodes", "rel": "ep1/07-cover/ok.png", "x": 0.1, "y": 0.1, "w": 0.3, "h": 0.3, "comment": "合法批注"}
    missing_a = {"root": "episodes", "rel": "ep1/07-cover/gone.png", "x": 0.1, "y": 0.1, "w": 0.3, "h": 0.3, "comment": "重要失效意见"}

    # 1. _merge_carry_frame 绝不静默截断 >12 批注，且多条带引用文本合并为标准单一信封
    q1_text = "[引用助手原文]\n> 原话A\n\n[回复]\n回复1"
    q2_text = "[引用助手原文]\n> 原话B\n\n[回复]\n回复2"
    merged = protocol._merge_carry_frame([
        {"id": "q1", "text": q1_text, "annotations": [good_a] * 8},
        {"id": "q2", "text": q2_text, "annotations": [good_a] * 6},
    ])
    assert len(merged["annotations"]) == 14
    assert "[引用助手原文 1]" in merged["text"] and "[引用助手原文 2]" in merged["text"]
    assert merged["text"].endswith("[回复]\n回复1\n回复2")

    # 2. _dispatch_carry_items（带真实 steer_lock）：8 + 6 = 14 → 前 8 送达且验证入队 next_frame 内容，后 6 退回
    sent_frames: list[dict] = []

    class _FakeWriter:
        def send(self, frame: dict) -> None:
            sent_frames.append(frame)

    out_q: queue.Queue = queue.Queue()
    slots = {
        "out": out_q,
        "steer": [],
        "steer_lock": threading.Lock(),
        "in_flight": True,
        "shutdown": False,
        "eof": False,
    }
    host = SimpleNamespace(root=repo)
    protocol._dispatch_carry_items(
        slots, _FakeWriter(),
        [
            {"id": "q1", "text": "批1", "annotations": [good_a] * 8},
            {"id": "q2", "text": "批2", "annotations": [good_a] * 6},
        ],
        turn_id="t1", host=host, ep_dir=ep,
    )
    assert any(f["t"] == "notice" and f["code"] == "annotations_split" for f in sent_frames)
    ret_frames = [f for f in sent_frames if f["t"] == "steer_returned"]
    assert len(ret_frames) == 1 and [i["id"] for i in ret_frames[0]["items"]] == ["q2"]
    deliv = [f for f in sent_frames if f["t"] == "steer_delivered"]
    assert len(deliv) == 1 and deliv[0]["ids"] == ["q1"]
    kind, next_frame, next_rid = out_q.get_nowait()
    assert kind == "user_message" and next_rid is None
    assert next_frame["text"] == "批1"
    assert next_frame.get("_from_carry") is True
    assert len(next_frame.get("_pre_resolved", [])) == 8

    # 3. P1-2：shutdown 或 eof 窗口内绝不发 steer_delivered，原样退回全部 carry 并释放 in_flight
    for flag in ("shutdown", "eof"):
        sent_frames.clear()
        s_exit = {
            "out": queue.Queue(),
            "steer": [],
            "steer_lock": threading.Lock(),
            "in_flight": True,
            "shutdown": flag == "shutdown",
            "eof": flag == "eof",
        }
        protocol._dispatch_carry_items(
            s_exit, _FakeWriter(),
            [{"id": "q-shut", "text": "未落盘", "annotations": [good_a]}],
            turn_id="t-shut", host=host, ep_dir=ep,
        )
        assert not any(f["t"] == "steer_delivered" for f in sent_frames)
        assert any(f["t"] == "steer_returned" and f["items"][0]["id"] == "q-shut" for f in sent_frames)
        assert s_exit["in_flight"] is False and s_exit["out"].empty()

    # 4. P1-1：解码期间收到 KeyboardInterrupt 不崩进程，原样退回并释放 in_flight
    sent_frames.clear()
    s_kb = {
        "out": queue.Queue(),
        "steer": [],
        "steer_lock": threading.Lock(),
        "in_flight": True,
        "shutdown": False,
        "eof": False,
    }
    orig_resolve = vision.resolve_annotations
    monkeypatch.setattr(vision, "resolve_annotations", lambda *a, **kw: (_ for _ in ()).throw(KeyboardInterrupt()))
    protocol._dispatch_carry_items(
        s_kb, _FakeWriter(),
        [{"id": "q-int", "text": "中断窗口", "annotations": [good_a]}],
        turn_id="t-int", host=host, ep_dir=ep,
    )
    monkeypatch.setattr(vision, "resolve_annotations", orig_resolve)
    assert not any(f["t"] == "steer_delivered" for f in sent_frames)
    assert any(f["t"] == "steer_returned" and f["items"][0]["id"] == "q-int" for f in sent_frames)
    assert s_kb["in_flight"] is False and s_kb["out"].empty()

    # 5. _dispatch_carry_items：全部含失效图片 → 绝不发 steer_delivered，发 steer_returned + notice 并释放 in_flight
    sent_frames.clear()
    slots2 = {
        "out": queue.Queue(),
        "steer": [],
        "steer_lock": threading.Lock(),
        "in_flight": True,
        "shutdown": False,
        "eof": False,
    }
    protocol._dispatch_carry_items(
        slots2, _FakeWriter(),
        [{"id": "q-bad", "text": "请修改", "annotations": [missing_a]}],
        turn_id="t2", host=host, ep_dir=ep,
    )
    assert not any(f["t"] == "steer_delivered" for f in sent_frames)
    assert any(f["t"] == "steer_returned" and f["items"][0]["id"] == "q-bad" for f in sent_frames)
    assert any(f["t"] == "notice" and f["code"] == "annotations_error" for f in sent_frames)
    assert slots2["in_flight"] is False and slots2["out"].empty()

    # 6. P1-5 & P1-7：逆序部分失败 [missing_a, good_a] → 保留合法图、发 notice，且 --continue _send_history 保留失效 comment
    sent_frames.clear()
    resolved_steer = protocol._resolve_steer_items(
        [{"id": "q-mix", "text": "补充说明", "annotations": [missing_a, good_a]}],
        repo_root=repo, ep_dir=ep, writer=_FakeWriter(),
    )
    assert len(resolved_steer[0]["annotations_meta"]["items"]) == 1
    assert resolved_steer[0]["annotations_meta"]["items"][0]["index"] == 2
    fmt = resolved_steer[0]["formatted_text"]
    assert "合法批注" in fmt and "重要失效意见" in fmt and "校验失败" in fmt and "补充说明" in fmt
    assert any(f["t"] == "notice" and f["code"] == "annotations_warn" for f in sent_frames)

    hist_frames: list[dict] = []

    class _HistWriter:
        def send(self, frame: dict) -> None:
            hist_frames.append(frame)

    msg_rec = {
        "k": "msg",
        "seq": 1,
        "origin": "user_steer",
        "message": {
            "role": "user",
            "content": fmt,
            vision.ANNOTATIONS_KEY: resolved_steer[0]["annotations_meta"],
        },
    }
    protocol._send_history(_HistWriter(), [msg_rec])
    assert len(hist_frames) == 1
    assert hist_frames[0]["steer"] is True
    assert len(hist_frames[0]["annotations"]) == 1
    assert "重要失效意见" in hist_frames[0]["text"] and "补充说明" in hist_frames[0]["text"]


def test_ready_frame_credential_source_contract(world, endpoint, tmp_path: Path) -> None:
    """ready 帧条件键 credential_source：env 路径不带（守 TX-0）；auth_match / auth_fallback 如实带出。"""
    from pipeline.agent import auth

    root, _episode = world

    # 1) env 路径（正常钥匙串注入）：不带 credential_source，与 TX-0 逐键一致
    proc_env = Protocol(root, endpoint, tmp=tmp_path / "env")
    try:
        ready_env = proc_env.wait_for_ready()
        assert ready_env["llm"] == "ok"
        assert "credential_source" not in ready_env
        proc_env.shutdown()
    finally:
        assert proc_env.finish() == 0

    # 2) auth_match：agent.local.json 的 api_key_env 在 env 为空，但 auth.local.json 匹配到 google
    auth_file = root / "config" / "auth.local.json"
    auth.complete_auth_flow(
        "google",
        {"mode": "api_key", "api_key": "AIza-proto-match-12345", "base_url": endpoint.url, "skip_probe": True},
        root=root,
    )
    (root / "config" / "agent.local.json").write_text(
        json.dumps({
            "base_url": "https://generativelanguage.googleapis.com/v1beta",
            "api_protocol": "google-generative-ai",
            "model": "gemini-4-hydrogen",
            "api_key_env": "GEMINI_API_KEY",
        }),
        encoding="utf-8",
    )
    proc_match = Protocol(
        root,
        endpoint,
        tmp=tmp_path / "match",
        env={"AVA_TEST_KEY": "", "GEMINI_API_KEY": "", "AVA_AUTH_PATH": str(auth_file)},
    )
    try:
        ready_match = proc_match.wait_for_ready()
        assert ready_match["llm"] == "ok"
        assert ready_match.get("credential_source") == "auth_match"
        assert ready_match.get("model") == "gemini-4-hydrogen"
        proc_match.shutdown()
    finally:
        assert proc_match.finish() == 0

    # 3) auth_fallback：无 agent*.json，纯靠 auth.local.json 首个已登录服务商
    for cfg_name in ("agent.local.json", "agent.json"):
        p = root / "config" / cfg_name
        if p.exists():
            p.unlink()
    proc_fb = Protocol(
        root,
        endpoint,
        tmp=tmp_path / "fb",
        env={"AVA_TEST_KEY": "", "GEMINI_API_KEY": "", "AVA_AUTH_PATH": str(auth_file)},
    )
    try:
        ready_fb = proc_fb.wait_for_ready()
        assert ready_fb["llm"] == "ok"
        assert ready_fb.get("credential_source") == "auth_fallback"
        proc_fb.shutdown()
    finally:
        assert proc_fb.finish() == 0

    # 4) agent.local.json JSON 损坏 + auth.local.json 有可用服务商 → auth_fallback_unmatched（桌面端不静默清 keyProblem）
    (root / "config" / "agent.local.json").write_text("{broken json", encoding="utf-8")
    proc_broken = Protocol(
        root,
        endpoint,
        tmp=tmp_path / "broken",
        env={"AVA_TEST_KEY": "", "GEMINI_API_KEY": "", "AVA_AUTH_PATH": str(auth_file)},
    )
    try:
        ready_broken = proc_broken.wait_for_ready()
        assert ready_broken["llm"] == "ok"
        assert ready_broken.get("credential_source") == "auth_fallback_unmatched"
        proc_broken.shutdown()
    finally:
        assert proc_broken.finish() == 0

    # 5) 降级启动（无 agent*.json 且无 auth.local.json）：llm=degraded，不带 credential_source，保留标准文案
    (root / "config" / "agent.local.json").unlink()
    proc_deg = Protocol(
        root,
        endpoint,
        tmp=tmp_path / "deg",
        env={"AVA_TEST_KEY": "", "GEMINI_API_KEY": "", "AVA_AUTH_PATH": str(tmp_path / "nonexistent.auth.json")},
    )
    try:
        ready_deg = proc_deg.wait_for_ready()
        assert ready_deg["llm"] == "degraded"
        assert "credential_source" not in ready_deg
        assert ready_deg["degrade_reason"] == "缺少 config/agent.json 或环境变量密钥"
        proc_deg.shutdown()
    finally:
        assert proc_deg.finish() == 0

    # 6) OAuth 过期且无 refresh_token → llm=degraded，不带 credential_source，degrade_reason 提示 /login anthropic
    exp_auth = tmp_path / "expired.auth.json"
    auth._save_provider_entry(
        exp_auth,
        auth.PROVIDER_MAP["anthropic"],
        {
            "type": "oauth",
            "access_token": "expired-tok",
            "refresh_token": "",
            "expires_at_ms": 1,
            "base_url": endpoint.url,
            "api_protocol": "anthropic-messages",
            "models": list(auth.PROVIDER_MAP["anthropic"].default_models),
        },
    )
    (root / "config" / "agent.local.json").write_text(
        json.dumps({
            "base_url": "https://api.anthropic.com",
            "api_protocol": "anthropic-messages",
            "model": "claude-opus-4-8",
            "api_key_env": "ANTHROPIC_API_KEY",
        }),
        encoding="utf-8",
    )
    proc_exp = Protocol(
        root,
        endpoint,
        tmp=tmp_path / "exp",
        env={"AVA_TEST_KEY": "", "ANTHROPIC_API_KEY": "", "AVA_AUTH_PATH": str(exp_auth)},
    )
    try:
        ready_exp = proc_exp.wait_for_ready()
        assert ready_exp["llm"] == "degraded"
        assert "credential_source" not in ready_exp
        assert "/login anthropic" in str(ready_exp["degrade_reason"])
        proc_exp.shutdown()
    finally:
        assert proc_exp.finish() == 0
