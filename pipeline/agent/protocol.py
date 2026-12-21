"""stdio 会话协议适配器（Spec 9 §2.1、§3、§4.4）。

host spawn 长驻子进程（一进程一期、不开端口）：入站/出站每行一个 JSON。
纪律：1) fd 隔离先于 import `pipeline.*`；2) 出站走独立写线程（MUT-38）；
3) 答复只经 `_deliver_answer`（TK-6）；4) EOF/`shutdown`/SIGTERM 一律不当作批准。
"""

from __future__ import annotations

import contextlib
import json
import math
import os
from pathlib import Path
import queue
import re
import signal
import sys
import threading
import time
from typing import Any, Callable

PROTOCOL_VERSION = 1
MAX_INBOUND_LINE_BYTES = 1_048_576
FRAME_DRAIN_TIMEOUT_S = 2

_RID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_LOGIN_ARGS_RE = re.compile(r"^\s*/login\s+\S", re.IGNORECASE)

# 入站帧的必需键（S9-R2：`rid` 是可选键，exact-keys 放宽为「必需键 + 可选 rid」）
_INBOUND_KEYS: dict[str, frozenset[str]] = {
    "user_message": frozenset({"text"}),
    "interrupt": frozenset({"turn_id"}),
    "answer": frozenset({"request_id", "decision", "feedback"}),
    "command": frozenset({"name", "arg"}),
    "shutdown": frozenset(),
}
# 入站帧的可选键（除 rid 外）：D81 §4.5 memory_ack 的 target（企划记忆对账）；user_message 的图片区域批注
_INBOUND_OPTIONAL: dict[str, frozenset[str]] = {
    "command": frozenset({"target"}),
    "user_message": frozenset({"annotations"}),
}
_COMMANDS = frozenset({"memory_ack", "scope", "compact", "models", "model", "thinking"})  # D91 加后三个


def _dump(frame: dict[str, Any]) -> bytes:
    return (json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


class FrameWriter:
    """无界队列 + 写线程（§2.1 出站）。任何线程都可 `send`。"""

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._seq = 0
        self.host_gone = False
        self.sid: str | None = None
        # D45：新会话的 sid 在首回合 `_open_session` 才生成；启动时取一次值会让该会话此后
        # 每一帧的 sid 都是 null（host 因此认不出活会话是哪个）。给了来源就按帧实时取。
        self.sid_source: Callable[[], str | None] | None = None
        self._thread = threading.Thread(target=self._run, name="proto-writer", daemon=True)
        self._thread.start()

    def send(self, frame: dict[str, Any]) -> None:
        if self.host_gone:
            return
        with self._lock:
            self._seq += 1
            seq = self._seq
        sid = self.sid_source() if self.sid_source is not None else self.sid
        payload = {"v": PROTOCOL_VERSION, "seq": seq, "sid": sid, **frame}
        self._queue.put(payload)

    def _run(self) -> None:
        while True:
            frame = self._queue.get()
            if frame is None:
                return
            data = _dump(frame)
            written = 0
            while written < len(data):
                try:
                    written += os.write(self._fd, data[written:])
                except OSError:
                    # EPIPE/EBADF：host 断了。静默丢弃，不抛给主线程（收尾与 turn_end 照写盘）
                    self.host_gone = True
                    return

    def close(self, timeout: float = FRAME_DRAIN_TIMEOUT_S) -> None:
        self._queue.put(None)
        self._thread.join(timeout)


class ProtocolError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class FrameReader(threading.Thread):
    """守护线程：逐行校验，按类型分派（§3.1）。"""

    def __init__(self, fd: int, writer: FrameWriter, slots: dict[str, Any]) -> None:
        super().__init__(name="proto-reader", daemon=True)
        self._fd = fd
        self._writer = writer
        self._slots = slots
        self._buffer = bytearray()
        self._dropping = False

    # ---- 读循环 ----

    def run(self) -> None:  # pragma: no cover - 线程体
        while True:
            try:
                chunk = os.read(self._fd, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                self._on_eof()
                return
            self._buffer.extend(chunk)
            while True:
                newline = self._buffer.find(b"\n")
                if newline < 0:
                    break
                line = bytes(self._buffer[:newline])
                del self._buffer[: newline + 1]
                self._dropping = False
                self._handle_line(line)
            if len(self._buffer) > MAX_INBOUND_LINE_BYTES and not self._dropping:
                self._dropping = True
                self._buffer.clear()
                self._error("E_TOO_LARGE", f"入站单行超过 {MAX_INBOUND_LINE_BYTES} 字节，已丢弃到下一个换行")

    def _on_eof(self) -> None:
        """stdin EOF：中断当前回合（作废挂起请求），主循环随后退出 0。"""
        slots = self._slots
        slots["eof"] = True
        # 与 shutdown 帧同一条出路（§2.8 表同一行）：有回合才打中断，然后**入队**唤醒主循环。
        # D33（M9 打包版实测）：此前只打中断不入队——空闲时主线程阻塞在 `out.get()` 的锁等上，
        # macOS 上 SIGINT 唤不醒它，进程读过 EOF 后永不退出（host 死后留下 PPID=1 的孤儿）。
        if slots["in_flight"]:
            with contextlib.suppress(Exception):
                slots["interrupt"].request()
        slots["out"].put(("eof", None, None))

    def _error(self, code: str, message: str, rid: str | None = None) -> None:
        frame: dict[str, Any] = {"t": "error", "code": code, "message": message}
        if rid:
            frame["rid"] = rid
        self._writer.send(frame)

    def _handle_line(self, line: bytes) -> None:
        if not line.strip():
            return
        try:
            frame = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._error("E_BAD_REQUEST", f"入站行不是合法 JSON：{exc}")
            return
        if not isinstance(frame, dict):
            self._error("E_BAD_REQUEST", "入站帧必须是 JSON 对象")
            return
        rid = frame.get("rid")
        if rid is not None and (not isinstance(rid, str) or not _RID_RE.match(rid)):
            self._error("E_BAD_REQUEST", "rid 必须是 ^[A-Za-z0-9_-]{1,64}$ 的字符串")
            return
        kind = frame.get("t")
        required = _INBOUND_KEYS.get(kind) if isinstance(kind, str) else None
        if required is None:
            self._error("E_BAD_REQUEST", f"未知入站帧类型: {kind!r}", rid)
            return
        # §3.1「公共键：`"v": 1`、`"t"`」对两个方向都成立：入站帧必须带 v 且等于 1。
        # M9 真实联调实测：此前这里只剔除 t/rid，host 按 spec 带上的 v 被当成多余键拒收，
        # 两侧的测试各按自己的理解写期望、各自全绿（Spec 10 RF-8）。
        if frame.get("v") != PROTOCOL_VERSION or isinstance(frame.get("v"), bool):
            self._error("E_BAD_REQUEST", f"入站帧必须带 \"v\": {PROTOCOL_VERSION}", rid)
            return
        keys = set(frame) - {"v", "t", "rid"} - _INBOUND_OPTIONAL.get(kind, frozenset())
        if keys != required:
            self._error(
                "E_BAD_REQUEST",
                f"{kind} 的键必须恰为 {sorted(required)}（+可选 rid），收到 {sorted(keys)}",
                rid,
            )
            return
        try:
            self._validate(kind, frame)
        except ProtocolError as exc:
            self._error(exc.code, exc.message, rid)
            return
        self._dispatch(kind, frame, rid)

    @staticmethod
    def _validate(kind: str, frame: dict[str, Any]) -> None:
        def need_str(key: str) -> str:
            value = frame.get(key)
            if not isinstance(value, str):
                raise ProtocolError("E_BAD_REQUEST", f"{kind}.{key} 必须是字符串")
            return value

        if kind == "user_message":
            text = need_str("text")
            has_annots = "annotations" in frame
            if has_annots:
                from pipeline.agent import vision

                try:
                    vision.validate_annotations_payload(frame["annotations"])
                except ValueError as exc:
                    raise ProtocolError("E_BAD_REQUEST", str(exc)) from exc
            # P0-3 防线：带引用信封或带图片批注的 `/login <参数>` 不会被 _is_model_command 消费，
            # 若放行会落盘进 session.jsonl 并发给远端 LLM，必须在入站层直接拒收。
            if has_annots and _LOGIN_ARGS_RE.match(text):
                raise ProtocolError("E_BAD_REQUEST", "请不要在带图片批注的消息中携带 /login 凭据参数，请使用登录弹窗")
            quotes, body = _parse_quoted_envelope(text)
            if quotes and _LOGIN_ARGS_RE.match(body):
                raise ProtocolError("E_BAD_REQUEST", "请不要在带引用回复中携带 /login 凭据参数，请使用登录弹窗")
        elif kind == "interrupt":
            need_str("turn_id")
        elif kind == "answer":
            need_str("request_id")
            need_str("decision")
            if frame.get("feedback") is not None and not isinstance(frame["feedback"], str):
                raise ProtocolError("E_BAD_REQUEST", "answer.feedback 必须是字符串或 null")
        elif kind == "command":
            name = need_str("name")
            if name not in _COMMANDS:
                raise ProtocolError("E_BAD_REQUEST", f"未知命令: {name!r}（可用: {sorted(_COMMANDS)}）")
            arg = frame.get("arg")
            if name == "scope":
                if arg not in ("asset", "auto"):
                    raise ProtocolError("E_BAD_REQUEST", "command{scope} 的 arg ∈ {asset, auto}")
            elif name in ("model", "thinking"):
                # D91：arg = 模型名 / 档位 / default；合法性由 model_switch 判（模型名要对照代理列表）
                if not isinstance(arg, str) or not arg.strip() or len(arg) > 200:
                    raise ProtocolError("E_BAD_REQUEST", f"command{{{name}}} 需要非空字符串 arg")
            elif arg is not None:
                raise ProtocolError("E_BAD_REQUEST", f"command{{{name}}} 不接受 arg")
            # D81 §4.5：memory_ack 可带 target（global 默认 / project = 本企划的企划记忆）
            target = frame.get("target")
            if target is not None and (name != "memory_ack" or target not in ("global", "project")):
                raise ProtocolError("E_BAD_REQUEST", "target 只用于 command{memory_ack}，取值 global / project")

    # ---- 分派 ----

    def _dispatch(self, kind: str, frame: dict[str, Any], rid: str | None) -> None:
        slots = self._slots
        if kind == "answer":
            _deliver_answer(slots, frame, rid)
            return
        if kind == "interrupt":
            current = slots.get("turn_id")
            if current is None or frame["turn_id"] != current:
                self._error("E_STALE", f"当前回合是 {current!r}，{frame['turn_id']!r} 已过期", rid)
                return
            slots["interrupt"].request()
            return
        if kind == "shutdown":
            slots["shutdown"] = True
            if slots["in_flight"]:
                with contextlib.suppress(Exception):
                    slots["interrupt"].request()
            slots["out"].put(("shutdown", frame, rid))
            return
        # user_message / command：跑起来之后才处理，但忙/未就绪要**立刻**回错
        if not slots["ready"]:
            self._error("E_NOT_READY", "会话尚未 ready", rid)
            return
        with slots["steer_lock"]:
            if slots["in_flight"]:
                # D149：模型 / 推理强度命令在回合在途时不报 E_BUSY——主循环顺序消费 out 队列，
                # 回合收尾后执行，override 对下个回合首个 LLM 请求生效（回合内 cfg 已绑定，
                # 更早生效没有意义）。回执照旧走 command_result{rid}，host 的 waiter 挂到那之前。
                if kind == "command" and frame.get("name") in MODEL_COMMANDS:
                    slots["out"].put((kind, frame, rid))
                    return
                has_annots = bool(frame.get("annotations"))
                if (
                    kind != "user_message" or slots["shutdown"] or slots["eof"]
                    or (not has_annots and frame["text"].strip() == COMPACT_COMMAND)  # /compact 是命令，不当排队消息送给模型
                    or (not has_annots and _is_model_command(frame["text"]))  # D91：/model、/thinking 同理
                ):
                    self._error("E_BUSY", "上一轮还在进行中", rid)
                    return
                # D79（照 Pi 的 steering）：回合在途时的消息排队，这批工具跑完、下一次请求前送达
                slots["steer_seq"] += 1
                item: dict[str, Any] = {"id": f"q{slots['steer_seq']}", "text": frame["text"]}
                if has_annots:
                    item["annotations"] = frame["annotations"]
                slots["steer"].append(item)
                queued: dict[str, Any] = {"t": "queued", "id": item["id"], "text": item["text"]}
                if has_annots:
                    queued["annotations"] = frame["annotations"]
                if rid:
                    queued["rid"] = rid
                self._writer.send(queued)
                return
            # 旗标由读者置、主循环清：否则「帧已入队、主循环还没开始跑」的那几毫秒里，
            # 第二条消息会被当成新回合排进去（真机手验实测）。
            slots["in_flight"] = True
        slots["out"].put((kind, frame, rid))


def _deliver_answer(slots: dict[str, Any], frame: dict[str, Any], rid: str | None = None) -> None:
    """全仓唯一的答复投递点（TK-6 用 AST 断言调用点恰 1 处）。

    严格绑定：请求必须打开中、`decision` 必须在 options 里、`feedback` 只在允许时接受。
    EOF、超时、进程退出一律作废，从不算批准。
    """
    writer: FrameWriter = slots["writer"]
    if frame["request_id"] in slots.get("closed_requests", ()):
        # 已关闭的请求号单独一个错误码（§3.1）：与「从没见过这个号」必须可区分（MUT-20）
        writer.send({"t": "error", "code": "E_REQUEST_CLOSED",
                     "message": f"请求 {frame['request_id']} 已关闭"})
        return
    entry = slots["pending"].get(frame["request_id"])
    if entry is None:
        writer.send({"t": "error", "code": "E_UNKNOWN_REQUEST",
                     "message": f"没有打开中的请求 {frame['request_id']}"})
        return
    if frame["decision"] not in entry["options"]:
        writer.send({"t": "error", "code": "E_BAD_REQUEST",
                     "message": f"decision 必须 ∈ {list(entry['options'])}"})
        return
    feedback = frame.get("feedback")
    if feedback and not entry["feedback_allowed"]:
        writer.send({"t": "error", "code": "E_BAD_REQUEST",
                     "message": f"请求 {frame['request_id']} 不接受 feedback"})
        return
    entry["answer"] = {
        "request_id": frame["request_id"],
        "decision": frame["decision"],
        "feedback": feedback,
        "channel": "protocol",
        "latency_s": max(0.0, time.time() - entry["opened_at"]),
    }
    if rid:
        entry["rid"] = rid
    entry["event"].set()


class _LogStream:
    """`sys.stdout` 的替身：逐行转 `log` 帧（§2.1 第 4 步）。"""

    def __init__(self, writer: FrameWriter, stream: str = "stdout") -> None:
        self._writer = writer
        self._stream = stream
        self._buffer = ""
        self._lock = threading.Lock()

    def write(self, text: str) -> int:
        with self._lock:  # 行缓冲加锁（🟡-C：`_drain` 线程也在写）
            self._buffer += text
            while "\n" in self._buffer:
                line, _, self._buffer = self._buffer.partition("\n")
                self._writer.send({"t": "log", "stream": self._stream, "text": line})
        return len(text)

    def flush(self) -> None:
        with self._lock:
            if self._buffer:
                self._writer.send({"t": "log", "stream": self._stream, "text": self._buffer})
                self._buffer = ""

    def isatty(self) -> bool:
        return False


def _build_activity_frame(payload: dict[str, Any], default_turn_id: str) -> dict[str, Any] | None:
    """按 phase 白名单构造 `t: "activity"` 帧，确保与 TS `convFrames.REQUIRED/CONDITIONAL` 双向键集零偏差（TX-0）。"""
    phase = str(payload.get("phase") or "")
    step_raw = payload.get("step", 0)
    step = int(step_raw) if isinstance(step_raw, int) and not isinstance(step_raw, bool) and step_raw >= 0 else 0
    since_raw = payload.get("since_ms")
    since_ms = (
        int(since_raw)
        if isinstance(since_raw, int) and not isinstance(since_raw, bool) and since_raw >= 0
        else int(time.time() * 1000)
    )
    frame: dict[str, Any] = {
        "t": "activity",
        "turn_id": str(payload.get("turn_id") or default_turn_id or ""),
        "phase": phase,
        "step": step,
        "since_ms": since_ms,
    }
    if phase == "requesting":
        t_s = payload.get("timeout_s")
        timeout_val = (
            float(t_s)
            if isinstance(t_s, (int, float)) and not isinstance(t_s, bool) and math.isfinite(float(t_s))
            else None
        )
        eff = payload.get("effort")
        frame.update({
            "payload_bytes": int(payload.get("payload_bytes") or 0),
            "est_tokens": int(payload.get("est_tokens") or 0),
            "model": str(payload.get("model") or ""),
            "effort": str(eff) if eff is not None else None,
            "timeout_s": timeout_val,
        })
        return frame
    if phase == "thinking":
        frame["has_stream"] = bool(payload.get("has_stream", False))
        return frame
    if phase == "streaming":
        return frame
    if phase == "tools":
        raw_active = payload.get("active")
        active: list[dict[str, Any]] = []
        if isinstance(raw_active, list):
            for item in raw_active:
                if not isinstance(item, dict):
                    continue
                active.append({
                    "index": int(item.get("index") or 0),
                    "name": str(item.get("name") or ""),
                    "summary": str(item.get("summary") or ""),
                    "started_ms": int(item.get("started_ms") or since_ms),
                })
        frame["active"] = active
        return frame
    if phase == "retrying":
        delay_raw = payload.get("delay_s", 0)
        delay_val = (
            float(delay_raw)
            if isinstance(delay_raw, (int, float))
            and not isinstance(delay_raw, bool)
            and math.isfinite(float(delay_raw))
            else 0.0
        )
        frame.update({
            "attempt": int(payload.get("attempt") or 1),
            "max_attempts": int(payload.get("max_attempts") or 1),
            "delay_s": delay_val,
            "reason": str(payload.get("reason") or "")[:240],
            "action": str(payload.get("action") or "same_payload"),
        })
        return frame
    if phase == "compacting":
        frame["reason"] = str(payload.get("reason") or "manual")
        return frame
    if phase == "awaiting_human":
        tool_val = payload.get("tool")
        frame.update({
            "request_id": str(payload.get("request_id") or ""),
            "kind": str(payload.get("kind") or ""),
            "tool": str(tool_val) if tool_val is not None else None,
        })
        return frame
    if phase == "wrapup":
        frame["reason"] = str(payload.get("reason") or "")
        return frame
    return None


class ProtocolChannel:
    """HumanChannel 的协议实现（§4.4）。"""

    name = "protocol"

    def __init__(self, writer: FrameWriter, slots: dict[str, Any]) -> None:
        self.writer = writer
        self.slots = slots

    def is_tty(self) -> bool:
        # S7-R1 明确承认这只是「只能由人在 UI 上点击触发」，不受 isatty 保护
        return True

    # ---- 出站 ----

    def show(self, kind: str, payload: dict[str, Any]) -> None:
        if kind in ("stdout", "stderr"):
            self.writer.send({"t": "log", "stream": kind, "text": str(payload.get("text", ""))})
        elif kind == "tool":
            frame = {"t": "tool", "turn_id": self.slots.get("turn_id")}
            frame.update(payload)
            self.writer.send(frame)
        elif kind == "notice":
            self.writer.send({
                "t": "notice", "level": str(payload.get("level", "info")),
                "code": str(payload.get("code", "")), "text": str(payload.get("text", "")),
            })
        elif kind == "interim_answer":
            # D79：模型本已作答、因排队消息而续了一轮——这条答复不再是回合终稿，先推上屏
            step = payload.get("step")
            self.writer.send({
                "t": "assistant",
                "turn_id": str(payload.get("turn_id") or self.slots.get("turn_id") or ""),
                "kind": "answer",
                "text": str(payload.get("text", "")),
                **({"step": int(step)} if isinstance(step, int) and not isinstance(step, bool) else {}),
            })
        elif kind == "thinking_delta":
            text = str(payload.get("text", ""))
            if text:
                step = payload.get("step")
                extra = {"step": int(step)} if isinstance(step, int) and not isinstance(step, bool) else {}
                self.writer.send({"t": "thinking_delta", "turn_id": str(payload.get("turn_id") or self.slots.get("turn_id") or ""), "text": text, **extra})
        elif kind == "thinking":
            text = str(payload.get("text", ""))
            if text:
                step = payload.get("step")
                extra = {"step": int(step)} if isinstance(step, int) and not isinstance(step, bool) else {}
                self.writer.send({"t": "thinking", "turn_id": str(payload.get("turn_id") or self.slots.get("turn_id") or ""), "text": text, **extra})
        elif kind == "assistant_delta":
            text = str(payload.get("text", ""))
            if text:
                step = payload.get("step")
                extra = {"step": int(step)} if isinstance(step, int) and not isinstance(step, bool) else {}
                self.writer.send({"t": "assistant_delta", "turn_id": str(payload.get("turn_id") or self.slots.get("turn_id") or ""), "text": text, **extra})
        elif kind == "activity":
            act = _build_activity_frame(payload, str(self.slots.get("turn_id") or ""))
            if act is not None:
                self.slots["current_step"] = act["step"]
                self.writer.send(act)
        elif kind == "episode_bound":
            self.writer.send({
                "t": "episode_bound",
                "episode": str(payload.get("episode") or ""),
                "session_kind": str(payload.get("session_kind") or "episode"),
                "scope": str(payload.get("scope") or "creative"),
                "migrated": bool(payload.get("migrated")),
                "messages": int(payload.get("messages") or 0),
            })
        # "echo" / "card"：终端专用，协议下由 tool 帧的 summary 与 request 帧承担

    # ---- 人审 ----

    def ask(self, request) -> Any:
        from pipeline.agent.session import HumanAnswer

        entry = {
            "options": tuple(request.options),
            "feedback_allowed": bool(request.feedback_allowed),
            "event": threading.Event(),
            "answer": None,
            "closed": False,
            "opened_at": time.time(),
            "rid": None,
        }
        self.slots["pending"][request.request_id] = entry
        self.writer.send({
            "t": "request",
            "request_id": request.request_id,
            "kind": request.kind,
            "turn_id": request.turn_id,
            "title": request.title,
            "card_text": request.card_text,
            "fields": request.fields,
            "options": list(request.options),
            "feedback_allowed": bool(request.feedback_allowed),
            # D82 Q5：条件键（TS 侧 convFrames.CONDITIONAL.request 登记）；没有摘要的卡不带这个键
            **({"card_summary": request.card_summary} if request.card_summary is not None else {}),
        })
        req_tool = (
            str(request.fields["tool"])
            if isinstance(request.fields, dict) and request.fields.get("tool")
            else None
        )
        act_wait = _build_activity_frame(
            {
                "turn_id": str(request.turn_id or self.slots.get("turn_id") or ""),
                "phase": "awaiting_human",
                "step": int(self.slots.get("current_step") or 0),
                "since_ms": int(time.time() * 1000),
                "request_id": request.request_id,
                "kind": request.kind,
                "tool": req_tool,
            },
            str(self.slots.get("turn_id") or ""),
        )
        if act_wait is not None:
            self.writer.send(act_wait)
        try:
            while not entry["event"].wait(0.2):
                if self.slots.get("eof") or self.slots.get("shutdown"):
                    break  # 一律作废，从不算批准
            if entry["answer"] is None:
                self._close(request.request_id, reason="voided", decision=None, rid=None)
                raise KeyboardInterrupt
            answer = entry["answer"]
            self._close(request.request_id, reason="answered", decision=answer["decision"],
                        rid=entry["rid"])
            return HumanAnswer(
                answer["request_id"], answer["decision"], answer["feedback"],
                "protocol", answer["latency_s"],
            )
        except BaseException:
            self._close(request.request_id, reason="voided", decision=None, rid=None)
            raise
        finally:
            entry["closed"] = True
            # 关掉的号要留在册上：重复答复回 E_REQUEST_CLOSED，而不是「没见过」
            self.slots.setdefault("closed_requests", set()).add(request.request_id)
            self.slots["pending"].pop(request.request_id, None)

    def _close(self, request_id: str, *, reason: str, decision: str | None,
               rid: str | None) -> None:
        entry = self.slots["pending"].get(request_id) or {}
        if entry.get("closed"):
            return
        entry["closed"] = True
        # §3.1 键集恰为 request_id / reason / decision（作废时 decision 为 null）+ 回显的 rid。
        # D36（M9 实测）：此前作废帧省略 decision、另带表外的 cause——host 的 parseOutFrame
        # 按 §3.1 要求 decision 在场，整帧判 malformed 丢弃，作废的卡于是永远留在待答区与徽标里。
        # 作废原因只进盘（session.jsonl 的 request_closed 记录带 cause），不上帧（Spec 10 🔵-2）。
        frame: dict[str, Any] = {"t": "request_closed", "request_id": request_id, "reason": reason,
                                 "decision": decision}
        if rid:
            frame["rid"] = rid
        self.writer.send(frame)


# ---------------------------------------------------------------------------
# 主循环
# ---------------------------------------------------------------------------


def _approval_items(ep_dir) -> tuple[list[dict[str, Any]], str | None]:
    """`stop_points.items`（§6.3：只取这几个键，绝不多带 mtime_ns 之类）。"""
    from pipeline import approvals

    try:
        pendings = approvals.list_pending(ep_dir)
    except Exception as exc:  # ensure_pending 失败也要照发（TP-15）
        return [], str(exc)
    return [
        {
            "approval_id": item.approval_id,
            "type": item.type,
            "created_at": item.created_at,
            "artifacts": [a.path for a in item.artifacts],
            "options": list(item.options),
            "note": item.note,
            "answer_via": "decision_bar",
        }
        for item in pendings
    ], None


def _send_stop_points(writer: FrameWriter, ep_dir, turn_id: str | None) -> None:
    items, error = _approval_items(ep_dir)
    writer.send({"t": "stop_points", "items": items, "turn_id": turn_id})
    if error:
        writer.send({"t": "notice", "level": "warn", "code": "stop_points_unavailable",
                     "text": f"读取挂起停机点失败：{error}"})


def _idle_notice(writer: FrameWriter) -> None:
    """空闲态（等消息 / ready 之后的收尾）收到中断：与终端一致——不退出，只提示。"""
    writer.send({"t": "notice", "level": "info", "code": "interrupt_ignored",
                 "text": "空闲态收到中断，已忽略（只有回合内才有停止语义）"})


def _idle_tolerated(writer: FrameWriter, action) -> None:
    """ready 之后、主循环之前的那些动作：期间的中断按空闲中断处理（MUT-31）。"""
    try:
        action()
    except KeyboardInterrupt:
        _idle_notice(writer)


def _ensure_pending(ep_dir, status) -> None:
    from pipeline import approvals

    with contextlib.suppress(Exception):
        approvals.ensure_pending(ep_dir, status)


def _role_of(origin: str) -> str:
    if origin in ("user", "user_steer"):  # D79：回合中途送达的排队消息在历史里照常是用户消息
        return "user"
    if origin == "assistant":
        return "assistant"
    if origin in ("tool", "synthetic_tool"):
        return "tool"
    return "system_note"


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    # ① TTY 检查必须在 fd 0 被换掉之前（§3.6：stdin 是 TTY → 2）
    try:
        if sys.stdin.isatty():
            print("protocol: 本入口只服务 host 的管道（stdin 是 TTY）", file=sys.stderr)
            return 2
    except (OSError, ValueError):
        return 2

    # ② fd 隔离（先于 import 任何 pipeline.*，🔵-11）
    try:
        proto_out = os.dup(1)
        proto_in = os.dup(0)
    except OSError as exc:
        print(f"protocol: 无法隔离协议 fd：{exc}", file=sys.stderr)
        return 2
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(2, 1)          # C 层写 fd 1 / 继承 fd 1 的子进程 → stderr
    os.dup2(devnull, 0)    # input() 与继承 stdin 的子进程读到 EOF
    os.close(devnull)

    writer = FrameWriter(proto_out)
    sys.stdout = _LogStream(writer, "stdout")
    slots: dict[str, Any] = {
        "writer": writer, "pending": {}, "in_flight": False, "ready": False, "eof": False,
        "shutdown": False, "turn_id": None, "terminating": False,
        "out": queue.Queue(), "interrupt": None,
        # D79：回合在途时到达的用户消息（[{id, text}]）；读者线程追加、主线程取走，同一把锁护着 in_flight
        "steer": [], "steer_seq": 0, "steer_lock": threading.Lock(),
    }
    reader = FrameReader(proto_in, writer, slots)
    reader.start()

    # ③ 到这里才 import 仓内模块
    from pipeline import paths
    from pipeline.agent import status_card
    from pipeline.agent.assembly import SessionContextTracker, assemble_resident_prompt
    from pipeline import project as project_mod
    from pipeline.agent.cli import check_code_freeze, explain_episode_target
    from pipeline.agent.llm import LLMError, last_llm_config_error
    from pipeline.agent.session import SessionHost, prepare_resume, resume_idea
    from pipeline.agent.session_log import (
        DataUnreachable,
        EpisodeLease,
        SessionLocked,
        SessionLogBroken,
        acquire_idea_lease,
        claim_sid,
        list_sessions,
        read_log,
        release_sid,
        resume_target,
    )
    from pipeline.status import inspect_episode

    def fail(code: str, message: str, rc: int) -> int:
        writer.send({"t": "error", "code": code, "message": message})
        writer.send({"t": "bye", "reason": "error"})
        writer.close()
        return rc

    # ④ 解析参数：<期目录> [--continue [<前缀>]] 或 --idea [--continue <前缀> | --fresh]
    # D58：选题会话可存多段——`--continue <前缀>` 恢复指定段，`--fresh` 开新段，裸 `--idea` 恢复最近段（不变）
    idea = "--idea" in args
    fresh = "--fresh" in args
    # D81：--project <企划目录>（与 --idea、期目录互斥）；--fresh 对企划会话即「开新会话」（与不带 --continue 相同）
    project_arg: str | None = None
    if "--project" in args:
        at = args.index("--project")
        if at + 1 >= len(args) or args[at + 1].startswith("--"):
            return fail("E_BAD_REQUEST", "用法: --project <企划目录> [--continue [<前缀>] | --fresh]", 2)
        project_arg = args[at + 1]
        args = args[:at] + args[at + 2:]
    rest = [a for a in args if a not in ("--idea", "--fresh")]
    resume_prefix: str | None = None
    want_continue = False
    if "--continue" in rest:
        index = rest.index("--continue")
        want_continue = True
        tail = rest[index + 1:]
        rest = rest[:index]
        if len(tail) > 1:
            return fail("E_BAD_REQUEST", "用法: <期目录> --continue [<会话号前缀>]", 2)
        resume_prefix = tail[0] if tail else None
    if fresh and ((not idea and project_arg is None) or want_continue):
        return fail("E_BAD_REQUEST", "--fresh 只用于 --idea / --project，且不与 --continue 同用", 2)
    if project_arg is not None:
        if idea or rest:
            return fail("E_BAD_REQUEST", "--project 不与 --idea、期目录同用", 2)
        literal = project_mod.literal_episode_path(project_arg) if Path(project_arg).is_absolute() else (
            paths.ROOT / "data" / "episodes" / project_arg)
        if literal is None or project_mod.classify_dir(literal) != "project":
            return fail("E_BAD_REQUEST", f"不是企划目录：{project_arg}", 2)
        ep_dir = literal
    elif idea:
        if rest:
            return fail("E_BAD_REQUEST", "--idea 不接受期目录", 2)
        if want_continue and resume_prefix is None:
            return fail("E_BAD_REQUEST", "用法: --idea --continue <会话号前缀>（不带 --continue 即恢复最近段）", 2)
        ep_dir = None
    else:
        if len(rest) != 1:
            return fail("E_BAD_REQUEST", "用法: <期目录> [--continue [<前缀>]] 或 --idea", 2)
        ep_dir, why = explain_episode_target(rest[0])
        if ep_dir is None:
            # D81 §4.1：企划目录不再能作为期目录打开（母目录曾被当成期开会话，§三 #2）
            if "企划目录" in why:
                return fail("E_BAD_REQUEST", why, 2)
            return fail("E_NO_EPISODE", why, 4)
    # idea 与期会话同一道闸（Spec 18 §3.1：idea 也落盘了，data/ 不可达就无处可写）
    if not (paths.ROOT / "data").is_dir():
        return fail("E_DATA_UNREACHABLE", f"data/ 不可达：{paths.ROOT / 'data'}", 4)

    # ⑤ 协议进程取期日志句柄（D157 起**不再**拿整期排他锁）；idea 取库级 `data/_idea` 的句柄。
    # 取不到 = data 不可达 / 目录建不出——照样报错退出，不许静默退回「退出即丢」（Spec 18 §3.1 🟡-1）
    lease = None
    try:
        lease = EpisodeLease.acquire(ep_dir) if ep_dir is not None else acquire_idea_lease(paths.ROOT)
    except DataUnreachable as exc:
        return fail("E_DATA_UNREACHABLE", str(exc), 4)
    except (SessionLocked, SessionLogBroken) as exc:
        return fail("E_SESSION_LOCKED", str(exc), 3)

    host = SessionHost(
        ep_dir, root=paths.ROOT, channel=ProtocolChannel(writer, slots),
        log_dir=lease.ep_dir if lease is not None else None,
    )
    host.lease = lease
    slots["interrupt"] = host.interrupt
    claimed_sid: str | None = None  # D157：本进程占住的 sid（finally 里释放）

    # ⑥ --continue 的会话选择（D157：sid 由 claim_sid 上「同 sid 至多一活」presence 锁，
    # 锁的是在跑目标段本身——新会话还没 sid，等首回合 _open_session 里 claim）
    continue_status = "new"
    resume_state: dict[str, Any] | None = None
    others: list[dict[str, Any]] = []
    if ep_dir is not None:
        summaries = list_sessions(read_log(ep_dir))
        sid = lease.sid if lease is not None else None
        others = [
            {"sid": s.sid, "messages": s.messages, "last_activity": s.last_activity}
            for s in summaries if s.sid != sid
        ]
        if want_continue:
            target, candidates = resume_target(summaries, resume_prefix)
            if candidates:
                return fail("E_BAD_REQUEST",
                            "会话号前缀不唯一：" + ", ".join(c.sid[:8] for c in candidates), 2)
            if target is None:
                continue_status = "no_session"
            else:
                try:
                    claim_sid(lease.ep_dir, target.sid)
                    claimed_sid = target.sid
                except (SessionLocked, SessionLogBroken) as exc:
                    return fail("E_SESSION_LOCKED", str(exc), 3)
                state = prepare_resume(host, target.sid)
                continue_status = state["status"]
                if state["status"] == "resumed":
                    resume_state = state
                    host.sid = target.sid
    elif want_continue:
        # D58：恢复指定的选题段（与期会话 --continue <前缀> 同一套选择与恢复）
        target, candidates = resume_target(list_sessions(lease.read() if lease is not None else b""), resume_prefix)
        if candidates:
            return fail("E_BAD_REQUEST",
                        "会话号前缀不唯一：" + ", ".join(c.sid[:8] for c in candidates), 2)
        if target is None:
            continue_status = "no_session"
        else:
            try:
                claim_sid(lease.ep_dir, target.sid)
                claimed_sid = target.sid
            except (SessionLocked, SessionLogBroken) as exc:
                return fail("E_SESSION_LOCKED", str(exc), 3)
            state = prepare_resume(host, target.sid)
            continue_status = state["status"]
            if state["status"] == "resumed":
                resume_state = state
                host.sid = target.sid
    elif not fresh:
        # idea：裸 --idea 恒恢复最近的可恢复段（Spec 18 §3.1）；--fresh 跳过，开新段（D58）
        try:
            state = resume_idea(host)
        except (SessionLocked, SessionLogBroken) as exc:
            return fail("E_SESSION_LOCKED", str(exc), 3)
        if state is not None:
            continue_status = state["status"]
            if state["status"] == "resumed":
                resume_state = state
                host.sid = state["sid"]
    writer.sid = host.sid
    writer.sid_source = lambda: host.sid

    # ⑦ ready
    config_err: str | None = None
    try:
        config = host.effective_llm_config(paths.ROOT)
    except LLMError as exc:
        config = None
        config_err = str(exc)
    if config is None and config_err is None:
        config_err = last_llm_config_error()
    is_project = host.session_kind == "project"
    status = inspect_episode(ep_dir) if ep_dir is not None and not is_project else None
    freeze_ok = check_code_freeze()
    # 先置 ready 再发帧：host 的契约是「收到 ready 就开始发消息」，反过来会必踩
    # 「帧已发出、旗标未置」的几毫秒窗口 → 首条消息被 E_NOT_READY 丢掉（真机冒烟实测）。
    slots["ready"] = True
    writer.send({
        "t": "ready",
        "episode": ep_dir.name if ep_dir is not None else None,
        "scope": "auto",
        "continue_status": continue_status,
        "llm": "ok" if config is not None else "degraded",
        "degrade_reason": None if config is not None else (config_err or "缺少 config/agent.json 或环境变量密钥"),
        "code_freeze_ok": bool(freeze_ok),
        "history_count": len(resume_state["messages"]) if resume_state else 0,
        "session_bytes": len(lease.read()) if lease is not None else 0,
        "other_sessions": others,
        # D64：继续会话时带回上次测得的上下文读数，新回合跑完前会话头标「上次」显示；新会话两项为 None
        "resume_prompt_tokens": resume_state["last_reading"][0] if resume_state else None,
        "resume_prompt_chars": resume_state["last_reading"][1] if resume_state else None,
        # D62 人裁决⑤：读数分母 = 当前模型标称窗口；表里没有为 None（不显示分母）
        "context_window": _context_window(host, ep_dir, status, "project" if is_project else None),
        # D81：会话类型与所属企划（卷 / 企划会话为企划目录名；普通期与选题为 null）
        "session_kind": host.session_kind,
        "project": host.project_dir.name if host.project_dir is not None else None,
        # D91：本会话实际模型与推理强度（界面常驻显示）
        **_model_info(host, ep_dir, status),
        # 仅当本次凭据由 auth.local.json 满足时带出条件键（TS 侧 convFrames.CONDITIONAL.ready 对拍）
        **(
            {"credential_source": config.credential_source}
            if config is not None and config.credential_source != "env"
            else {}
        ),
    })
    _send_model_config(writer, host, ep_dir, status)
    if not freeze_ok:
        writer.send({"t": "notice", "level": "warn", "code": "code_freeze",
                     "text": "pipeline/ 源码存在未提交改动，Code Freeze 护栏生效"})

    # ⑧ 历史帧（按 origin 映射 role；S9-R1 的 tool 角色带 ok/text）
    tracker = SessionContextTracker()
    messages: list[dict[str, Any]] = []
    if ep_dir is None:
        # idea：与终端 `ava idea` 同一语义——落 `data/_idea/session.jsonl`，启动即恢复最近段；
        # 常驻层按 idea.md 现装（messages[0] 不取旧的，与期会话 --continue 同一机制）
        host.bind_main(messages)
        tracker.resident_prompt = assemble_resident_prompt("idea", root=paths.ROOT).content
        tracker.active_scope = "idea"
        if resume_state:
            messages.append({
                "role": "system",
                "content": tracker.get_initial_system_prompt(),
            })
            messages.extend(resume_state["messages"])
            _send_history(writer, resume_state["records"], root=paths.ROOT)
    else:
        host.bind_main(messages)
        scope = "project" if is_project else _scope_of(status)
        tracker.resident_prompt = assemble_resident_prompt(scope, root=paths.ROOT).content
        tracker.active_scope = scope
        if resume_state:
            docs = dict(resume_state.get("docs") or {})
            # D81：企划注入（企划文件 / 企划记忆）另记在 project_injected，不进规程的 injected_paths
            proj_prefix = f"data/episodes/{host.project_dir.name}/" if host.project_dir is not None else None
            tracker.project_injected = {k: v for k, v in docs.items() if proj_prefix and k.startswith(proj_prefix)}
            tracker.injected_paths = {k for k in docs if k not in tracker.project_injected}
            tracker.active_step_key = resume_state.get("step_key")
            messages.append({
                "role": "system",
                "content": tracker.get_initial_system_prompt(),
            })
            messages.extend(resume_state["messages"])
            _send_history(writer, resume_state["records"], root=paths.ROOT)
    def _startup_tail() -> None:
        if ep_dir is not None:
            _send_ticket_notices(writer, ep_dir)
        if ep_dir is not None and not is_project:
            _ensure_pending(ep_dir, status)
            _send_stop_points(writer, ep_dir, None)
        else:
            # 回合外（ready 时）的那帧 turn_id 为 null（S9-R4 的括注）
            writer.send({"t": "stop_points", "items": [], "turn_id": None})

    _idle_tolerated(writer, _startup_tail)

    # ⑨ SIGTERM：中断 + 跳过收尾（§2.2 第 5 条）
    def _on_term(signum, frame):  # pragma: no cover - 信号处理
        # §2.2 第 5 条：中断 + 跳过收尾 + 写 turn_end{wrapup:"skipped"} + **退出 0**
        slots["terminating"] = True
        host.interrupt.skip_wrapup = True
        # 先入队、再打中断：`request()` 会在本线程**立刻**抛 KeyboardInterrupt 冲出处理器
        # （suppress(Exception) 拦不住它），放在后面这行就永远到不了 —— 回合已经结束，
        # 主循环却还在等队列（TP-11 实测：帧都对，进程就是不退）。中断照旧抛出，
        # 由回合内的延迟区/落点表接住。
        slots["out"].put(("shutdown", {"t": "shutdown"}, None))
        # 空闲时入队就足以唤醒主循环；再打中断只会落进 MUT-31 的空闲分支，
        # 在 bye 前多一条「空闲态收到中断」notice（N33，与 shutdown 帧的 `in_flight` 判定一致）
        if not slots["in_flight"]:
            return
        try:
            host.interrupt.request()
        except OSError:  # 线程已退出等：中断这条路走不通，但退出这件事已经排上了
            pass

    signal.signal(signal.SIGTERM, _on_term)
    # N40：中断走 `pthread_kill(SIGINT)` 打到主线程，靠的是 Python 的默认处理器把它变成
    # KeyboardInterrupt。以 SIGINT=SIG_IGN 继承启动（非交互 shell 的 `&` 后台进程）时 Python
    # 不装这个处理器，信号被内核丢弃、回合停不下，所以这里显式装回。必须是
    # `default_int_handler` 而不是 SIG_DFL：后者收到 SIGINT 直接杀进程，空闲 notice（MUT-31）
    # 与回合内的延迟区/落点表都接不住。
    signal.signal(signal.SIGINT, signal.default_int_handler)

    exit_code = 0
    try:
        while True:
            try:
                kind, frame, rid = slots["out"].get()
            except KeyboardInterrupt:
                # MUT-31：这里不忽略，进程就会被一次空闲点按死
                _idle_notice(writer)
                continue
            if kind == "shutdown":
                writer.send({"t": "bye", "reason": "shutdown"})
                break
            if slots["eof"]:
                writer.send({"t": "bye", "reason": "eof"})
                break
            if kind == "user_message" and not frame.get("annotations") and _is_model_command(frame["text"]):
                # D91：对话框里发 /model、/thinking 即切换（同 /compact：不进模型、不落 user 消息）
                exit_code = _run_model_command_turn(host, writer, slots, messages, ep_dir, frame["text"], rid)
                continue
            if kind == "user_message" and not frame.get("annotations") and frame["text"].strip() == COMPACT_COMMAND:
                # D62（人 2026-10-10）：对话框里发 /compact 即压缩，同 Claude Code / pi——不进模型、不落 user 消息
                exit_code = _run_compact_turn(host, writer, slots, messages, tracker, ep_dir, rid)
                continue
            if kind == "user_message":
                exit_code = _run_turn(host, writer, slots, messages, tracker, ep_dir, frame, rid)
                if host.ep_dir is not None and ep_dir != host.ep_dir:
                    ep_dir, lease, slots["scope_override"] = host.ep_dir, host.lease, None
                if slots["eof"]:
                    writer.send({"t": "bye", "reason": "eof"})
                    break
                continue
            if kind == "command":
                try:
                    _run_command(host, writer, slots, frame, rid,
                                 messages=messages, tracker=tracker, ep_dir=ep_dir)
                finally:
                    _release_in_flight(slots, writer, host=host, ep_dir=ep_dir)
    finally:
        slots["ready"] = False
        # D157 + ADR-0033：始终以 host 当前绑定的 log_dir/lease 释放，防止转正后同回合异常退出漏释新期锁
        sid_to_release = host.sid or claimed_sid
        active_lease = host.lease if host.lease is not None else lease
        active_dir = host.log_dir if host.log_dir is not None else (active_lease.ep_dir if active_lease is not None else None)
        if sid_to_release and active_dir is not None:
            release_sid(active_dir, sid_to_release)
        if active_lease is not None:
            active_lease.close()
        if lease is not None and lease is not active_lease:
            lease.close()
        sys.stdout.flush()
        writer.close()
    return exit_code


def _send_ticket_notices(writer, ep_dir) -> None:
    """D82 §4.8：本期 / 本企划有「已修」且还没走过被阻塞工序的工单 → 每张一条 `ticket_fixed` notice。

    只发给人看（notice 帧），不进模型消息；文本只由系统解析出的字段组成。解析失败的工单计数，不静默。
    """
    from pipeline import tickets

    try:
        fixed, bad = tickets.find_fixed(Path(ep_dir))
    except Exception:  # 提醒是旁路：读不了工单不许拖垮会话启动
        return
    for t in fixed:
        writer.send({"t": "notice", "level": "info", "code": "ticket_fixed", "text": tickets.notice_text(t)})
    if bad:
        writer.send({"t": "notice", "level": "warn", "code": "ticket_fixed",
                     "text": f"另有 {bad} 份工单解析失败（缺状态行等），没有参与续跑提醒"})


def _session_card(host, ep_dir, status, scope) -> str:
    """压缩回合要带的状态卡：企划会话用企划卡，卷会话带企划首行（D81 §6.3 ⑨）。"""
    from pipeline.agent.status_card import build_project_card, build_status_card

    if host.session_kind == "project":
        return build_project_card(ep_dir)
    return build_status_card(ep_dir, status, scope=scope,
                             project_dir=host.project_dir if host.session_kind == "volume" else None)


def _scope_of(status) -> str:
    from pipeline.agent.resolver import scope_of

    return scope_of(status) if status is not None else "creative"


def _history_calls(message: dict[str, Any], calls: dict[str, tuple[str, Any]]) -> None:
    """登记 assistant 消息里的 tool_calls：`tool_call_id → (工具名, 参数)`，供随后的 tool 记录回查（D76 / D176）。"""
    for call in message.get("tool_calls") or []:
        fn = (call or {}).get("function") or {}
        call_id, name = str((call or {}).get("id") or ""), fn.get("name")
        if not call_id or not isinstance(name, str):
            continue
        raw_args = fn.get("arguments")
        if raw_args is None or (isinstance(raw_args, str) and not raw_args.strip()):
            args: Any = {}
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            try:
                parsed = json.loads(raw_args)
                args = parsed if isinstance(parsed, dict) else {"_raw_arguments": str(raw_args)}
            except (TypeError, ValueError):
                args = {"_raw_arguments": str(raw_args)}
        calls[call_id] = (name, args)


def _opt_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _int_or_zero(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _send_history(
    writer: FrameWriter, records: list[dict[str, Any]], *, root: Path | None = None
) -> None:
    from pipeline.agent.compact import (
        STATUS_CARD_PREFIX,
        is_file_sync,
        is_model_handoff,
        is_status_card,
    )

    index = 0
    calls: dict[str, tuple[str, Any]] = {}
    cached_secrets: list[str] | None = None
    rolled_back = {
        str(r["turn_id"])
        for r in records
        if r.get("k") == "turn_rollback" and r.get("turn_id") is not None
    }

    def is_card_record(record: dict[str, Any], *, live: bool) -> bool:
        if record.get("k") != "msg":
            return False
        if live and record.get("turn_id") is not None and str(record.get("turn_id")) in rolled_back:
            return False
        message = record.get("message") or {}
        if is_status_card(message):
            return True
        return (
            record.get("origin") == "injection"
            and message.get("role") == "user"
            and str(message.get("content") or "").startswith(STATUS_CARD_PREFIX)
        )

    last_card_seq = None
    for record in records:
        if is_card_record(record, live=True):
            last_card_seq = record.get("seq")
    for record in records:
        # D173：与 session_log.rebuild_messages 同一口径，整回合滤除 turn_rollback 残留（含 user / tool / turn_end）
        turn_id = record.get("turn_id")
        if turn_id is not None and str(turn_id) in rolled_back:
            continue
        kind = record.get("k")
        if kind == "turn_end":
            # D173：回放非回滚回合的 turn_end 遥测，让历史回合拥有真实用时、工具数、0 工具标示与 D105 提醒
            stopped = str(record.get("stopped") or "done")
            if stopped == "command":
                continue
            thoughts_tok = _opt_int(record.get("thoughts_tokens"))
            end_frame: dict[str, Any] = {
                "t": "history",
                "index": index,
                "role": "turn_end",
                "text": "",
                "name": None,
                "stopped": stopped,
                "llm_calls": _int_or_zero(record.get("llm_calls")),
                "tool_calls": _int_or_zero(record.get("tool_calls")),
                "tool_executions": _int_or_zero(record.get("tool_executions")),
                "duplicates_rejected": _int_or_zero(record.get("duplicates_rejected")),
                "checkpoints": _int_or_zero(record.get("checkpoints")),
                "wrapup": str(record.get("wrapup") or "none"),
                "duration_s": round(float(record.get("duration_s") or 0.0), 3),
                "prompt_chars": _int_or_zero(record.get("prompt_chars")),
                "prompt_tokens": _opt_int(record.get("prompt_tokens")),
                "lookups": record.get("lookups") if isinstance(record.get("lookups"), dict) else None,
                "compacted": bool(record.get("compacted")),
                "tokens_before": _opt_int(record.get("tokens_before")),
                "tokens_after": _opt_int(record.get("tokens_after")),
            }
            if thoughts_tok is not None:
                end_frame["thoughts_tokens"] = thoughts_tok
            writer.send(end_frame)
            index += 1
            continue
        if kind != "msg":
            continue
        message = record.get("message") or {}
        if is_file_sync(message) or is_model_handoff(message):
            continue
        if is_card_record(record, live=False) and record.get("seq") != last_card_seq:
            continue
        _history_calls(message, calls)
        origin_str = str(record.get("origin", ""))
        role = _role_of(origin_str)
        if role == "assistant":
            # 延迟 import：协议进程 fd 隔离（main ②）必须先于任何 pipeline.* import（N48）
            from pipeline.agent.session import extract_thinking_text

            thinking_text = extract_thinking_text(message)
            if thinking_text:
                writer.send({
                    "t": "history", "index": index, "role": "thinking",
                    "text": thinking_text, "name": None,
                })
                index += 1
            text_str = str(message.get("content") or "")
            # D173：无可见正文的 assistant（含仅 tool_calls、仅 reasoning_content 或空壳消息）不发空助手行；思考文本已在上方单独发出
            if not text_str.strip():
                continue
            writer.send({
                "t": "history", "index": index, "role": "assistant",
                "text": text_str, "name": None,
            })
            index += 1
            continue
        frame: dict[str, Any] = {
            "t": "history", "index": index, "role": role,
            "text": str(message.get("content") or ""), "name": None,
        }
        if role == "user":
            if origin_str == "user_steer":
                # D173：与实时 steer_delivered 对齐，历史插话保留条件键 steer=True 防止中途答复后被误拆段
                frame["steer"] = True
            from pipeline.agent import vision

            annot_meta = message.get(vision.ANNOTATIONS_KEY)
            if isinstance(annot_meta, dict):
                pub = vision.public_annotations(annot_meta)
                if pub:
                    frame["text"] = str(annot_meta.get("user_text") or "")
                    frame["annotations"] = pub
        if role == "tool":
            # 延迟 import：协议进程 fd 隔离（main ②）必须先于任何 pipeline.* import，
            # 本函数是模块级的，拿不到 main() 里的局部 import（N48 实测 NameError）
            from pipeline.agent.session import (
                clean,
                is_duplicate_tool_result,
                is_human_rejected_tool_result,
                scrub_raw,
                scrub_str,
                tool_args_view,
                tool_flags,
                tool_result_preview,
                tool_summary,
                tool_verdict,
            )

            if cached_secrets is None:
                from pipeline.agent.tools import secret_values as _get_secret_values

                cached_secrets = _get_secret_values(root)
            ok, text = tool_flags(message.get("content"))
            frame["ok"] = ok
            frame["text"] = "" if ok else (scrub_raw(text, root, cached_secrets) if text else "")
            if ok is False and is_duplicate_tool_result(origin_str, message.get("content")):
                # D174：与实时 tool 帧的 duplicate 同口径透传（条件键，仅 True 时带出，过 TX-0 双向对拍）
                frame["duplicate"] = True
            human_rejected = ok is False and is_human_rejected_tool_result(origin_str, message.get("content"))
            # D76：按 tool_call_id 回查当时的调用——工具名照实给（查不到为 None，如修复插入的合成结果）；
            # bash 再带完整命令（与 tool 帧同一条件键），继续会话后的旧工具行也能复制
            name, args = calls.get(str(message.get("tool_call_id") or ""), (None, {}))
            frame["name"] = name
            if isinstance(name, str) and isinstance(args, dict):
                hist_summary = tool_summary(name, args, root=root, secret_values=cached_secrets)
                if hist_summary:
                    frame["summary"] = hist_summary
                # D176：与实时 tool 帧共用 tool_args_view 透传结构化入参（整次回放只取一次密钥列表）
                hist_args = tool_args_view(name, args, root=root, secret_values=cached_secrets)
                if hist_args is not None:
                    frame["args"] = hist_args
            if name == "bash":
                command = args.get("command") if isinstance(args, dict) else None
                frame["command"] = (
                    scrub_raw(command, root, cached_secrets) if isinstance(command, str) else ""
                )
                # D80：用途同 tool 帧的条件键（工具行主文本），剥控制字符并脱敏
                description = args.get("description") if isinstance(args, dict) else None
                frame["description"] = (
                    clean(scrub_raw(description, root, cached_secrets)).strip()
                    if isinstance(description, str)
                    else ""
                )
            if isinstance(name, str):
                # D173（3A）+ D176：与实时 tool 帧共用 tool_result_preview（先脱敏再截断），实时与历史口径完全一致
                r_meta, r_preview = tool_result_preview(
                    name,
                    args if isinstance(args, dict) else None,
                    message.get("content"),
                    human_rejected=human_rejected,
                    root=root,
                    secret_values=cached_secrets,
                )
                if r_meta is not None:
                    frame["result_meta"] = clean(scrub_raw(r_meta, root, cached_secrets))
                if r_preview is not None:
                    frame["result_preview"] = scrub_str(r_preview, root, cached_secrets)
            if ok is False and isinstance(name, str):
                # D118 + D176：历史重建的工具行同样带状态词（与 tool 帧同一条件键）
                command = args.get("command") if isinstance(args, dict) else None
                verdict = tool_verdict(
                    name,
                    command if isinstance(command, str) else "",
                    message.get("content"),
                    human_rejected=human_rejected,
                )
                if verdict is not None:
                    frame["verdict"] = verdict
            if name == "run_pipeline":
                # D82 §4.7：历史重建的工具行同样带交接文本（从日志里的结果重算），重启后按钮还在
                from pipeline.agent.tools import ticket_handoff

                handoff = ticket_handoff(message.get("content"))
                if handoff is not None:
                    frame["handoff"] = handoff
        writer.send(frame)
        index += 1


def _egress_blocked_text(error: str) -> str:
    """`egress_blocked` notice 正文：模式名只从模式表里认，不转述报错原文（不让请求内容借道出现）。"""
    from pipeline.agent.tools import RESTRICTED_EGRESS_PATTERNS

    hits = [p for p in RESTRICTED_EGRESS_PATTERNS if f"'{p}'" in error]
    what = f"受限路径「{hits[0]}」" if hits else "受限路径"
    return (
        f"本轮被出网护栏拦下并已回滚，请求没有发出：对话里出现了{what}。"
        "常见来源：对话里打出了该路径，或模型在工具参数里写了该路径。换个说法重问即可。"
    )


_QUOTE_SINGLE_HEADER = "[引用助手原文]"
_QUOTE_REPLY_HEADER = "[回复]"


def _parse_quoted_envelope(raw: str) -> tuple[list[str], str]:
    """解析桌面端 `quoteFormat.ts` 生成的引用信封；非严格信封原样返回 ([], raw)。"""
    norm = raw.replace("\r\n", "\n").replace("\r", "\n")
    lines = norm.split("\n")
    if len(lines) < 2:
        return [], raw
    first = lines[0]
    if first == _QUOTE_SINGLE_HEADER:
        multi = False
    elif first == "[引用助手原文 1]":
        multi = True
    else:
        return [], raw

    quotes: list[str] = []
    i = 0
    while i < len(lines):
        expected = f"[引用助手原文 {len(quotes) + 1}]" if multi else _QUOTE_SINGLE_HEADER
        if lines[i] != expected:
            return [], raw
        i += 1
        q_lines: list[str] = []
        while i < len(lines):
            line = lines[i]
            if line == ">":
                q_lines.append("")
                i += 1
            elif line.startswith("> "):
                q_lines.append(line[2:])
                i += 1
            else:
                break
        if not q_lines:
            return [], raw
        quotes.append("\n".join(q_lines))
        if i == len(lines):
            return ([], raw) if (multi and len(quotes) < 2) else (quotes, "")
        if lines[i] != "" or i + 1 >= len(lines):
            return [], raw
        i += 1
        nxt = lines[i]
        if nxt == _QUOTE_REPLY_HEADER:
            if multi and len(quotes) < 2:
                return [], raw
            body = "\n".join(lines[i + 1 :]) if i + 1 < len(lines) else ""
            return quotes, body
        if multi and nxt == f"[引用助手原文 {len(quotes) + 1}]":
            continue
        return [], raw
    return [], raw


def _merge_quoted_texts(texts: list[str]) -> str:
    """将多条排队文本合并为单一文本；若含引用信封则无损合成为标准单一信封，不破坏嵌套与回放。"""
    non_empty = [t for t in texts if t.strip()]
    if not non_empty:
        return ""
    if len(non_empty) == 1:
        return non_empty[0]
    parsed = [_parse_quoted_envelope(t) for t in non_empty]
    if not any(q for q, _ in parsed):
        return "\n\n".join(non_empty)
    all_quotes: list[str] = []
    all_bodies: list[str] = []
    for quotes, body in parsed:
        all_quotes.extend(quotes)
        cleaned_body = body.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
        if cleaned_body:
            all_bodies.append(cleaned_body)
    blocks: list[str] = []
    for idx, q in enumerate(all_quotes, start=1):
        header = _QUOTE_SINGLE_HEADER if len(all_quotes) == 1 else f"[引用助手原文 {idx}]"
        q_lines = [">" if line == "" else f"> {line}" for line in q.split("\n")]
        blocks.append(f"{header}\n" + "\n".join(q_lines))
    merged_body = "\n".join(all_bodies)
    if not merged_body:
        return "\n\n".join(blocks)
    return "\n\n".join(blocks) + f"\n\n{_QUOTE_REPLY_HEADER}\n{merged_body}"


def _resolve_steer_items(
    items: list[dict[str, Any]],
    *,
    repo_root: Path,
    ep_dir: Path | None,
    writer: FrameWriter | None = None,
) -> list[dict[str, Any]]:
    """把回合中途排队进入的带批注消息在送达模型前逐条解析；单张图失效不拖死同批合法图与文字，并显式通知用户。"""
    if not any(i.get("annotations") for i in items):
        return items
    from pipeline.agent import vision

    out: list[dict[str, Any]] = []
    warn_reasons: list[str] = []
    for item in items:
        raw_annots = item.get("annotations")
        if not raw_annots:
            out.append(item)
            continue
        user_text = str(item.get("text") or "")
        if not isinstance(raw_annots, list):
            err_msg = "annotations 格式非法"
            warn_reasons.append(err_msg)
            fallback = f"[图片区域批注校验失败：{err_msg}]"
            if user_text.strip():
                fallback = f"{fallback}\n\n{user_text}"
            out.append({**item, "formatted_text": fallback})
            continue

        ok_resolved: list[dict[str, Any]] = []
        bad_entries: list[tuple[int, Any, str]] = []
        for idx, raw_a in enumerate(raw_annots, start=1):
            try:
                one = vision.resolve_annotations([raw_a], repo_root=repo_root, ep_dir=ep_dir)[0]
                one["index"] = idx
                ok_resolved.append(one)
            except (ValueError, PermissionError, FileNotFoundError, OSError, RuntimeError) as exc:
                bad_entries.append((idx, raw_a, str(exc)))
                warn_reasons.append(f"#{idx}: {exc}")

        if not bad_entries:
            out.append({
                **item,
                "formatted_text": vision.format_annotations_text(ok_resolved, user_text),
                "annotations_meta": vision.make_annotations_meta(ok_resolved, user_text),
            })
            continue

        # 部分或全部校验失败：保留全部合法图投影 + 完整保留每条失效批注的原文 comment 与 user_text
        lines = [
            f"[图片区域批注（共 {len(raw_annots)} 处，其中 {len(bad_entries)} 处图片校验失败未附图）]"
        ]
        ok_by_idx = {int(r["index"]): r for r in ok_resolved}
        bad_by_idx = {idx: (raw_a, reason) for idx, raw_a, reason in bad_entries}
        for idx in range(1, len(raw_annots) + 1):
            if idx in ok_by_idx:
                r = ok_by_idx[idx]
                label = str(r.get("display_path") or r.get("rel") or "")
                x, y, w, h = float(r["x"]), float(r["y"]), float(r["w"]), float(r["h"])
                iw, ih = int(r.get("width") or 0), int(r.get("height") or 0)
                px_part = ""
                if iw > 0 and ih > 0:
                    x0, y0, x1, y1 = vision.clamp_pixel_box(x, y, w, h, iw, ih)
                    px_part = f"; 像素 ({x0},{y0})→({x1},{y1}) / {iw}×{ih}"
                lines.append(
                    f"- #{idx} {label} 选区 (x={x * 100:.1f}%, y={y * 100:.1f}%, "
                    f"w={w * 100:.1f}%, h={h * 100:.1f}%{px_part}): {r['comment']}"
                )
            else:
                raw_a, reason = bad_by_idx[idx]
                rel = raw_a.get("rel", "") if isinstance(raw_a, dict) else ""
                comment = str(raw_a.get("comment") or "").strip() if isinstance(raw_a, dict) else ""
                rel_part = f"{rel} " if rel else ""
                comment_part = f"：{comment}" if comment else ""
                lines.append(f"- #{idx} {rel_part}[图片区域批注校验失败：{reason}，未附图]{comment_part}")
        extra = user_text.strip()
        if extra:
            lines.append("")
            lines.append("[补充说明]")
            lines.append(extra)
        entry: dict[str, Any] = {**item, "formatted_text": "\n".join(lines)}
        if ok_resolved:
            # P1-5：--continue 历史恢复时 _send_history 用 annot_meta["user_text"] 还原用户气泡文字；
            # 把失效条目的批注正文与失败说明一并记入 history_user_text，避免历史回放丢失失效项意见。
            failed_notes: list[str] = []
            for idx, raw_a, reason in bad_entries:
                rel = raw_a.get("rel", "") if isinstance(raw_a, dict) else ""
                comment = str(raw_a.get("comment") or "").strip() if isinstance(raw_a, dict) else ""
                rel_part = f" {rel}" if rel else ""
                comment_part = f"：{comment}" if comment else ""
                failed_notes.append(f"[批注 #{idx}{rel_part} 校验失败未附图（{reason}）{comment_part}]")
            hist_parts = [*failed_notes]
            if extra:
                hist_parts.append(extra)
            entry["annotations_meta"] = vision.make_annotations_meta(ok_resolved, "\n".join(hist_parts))
        out.append(entry)

    if warn_reasons and writer is not None:
        summary = "；".join(warn_reasons[:3])
        if len(warn_reasons) > 3:
            summary += f" 等共 {len(warn_reasons)} 处"
        writer.send({
            "t": "notice",
            "level": "warn",
            "code": "annotations_warn",
            "text": f"排队送达的图片批注中有 {len(warn_reasons)} 处校验失败（{summary}），已保留批注文字但未附对应图片。",
        })
    return out


def _merge_carry_frame(carry: list[dict[str, Any]]) -> dict[str, Any]:
    """把回合收尾时遗留的排队消息合成下一回合 user_message 帧，绝不静默截断批注，并保持引用信封合法。"""
    texts = [str(i.get("text") or "") for i in carry if str(i.get("text") or "").strip()]
    merged: dict[str, Any] = {"text": _merge_quoted_texts(texts)}
    annots: list[dict[str, Any]] = []
    for item in carry:
        raw = item.get("annotations")
        if isinstance(raw, list):
            annots.extend(raw)
    if annots:
        merged["annotations"] = annots
    return merged


def _dispatch_carry_items(
    slots: dict[str, Any],
    writer: FrameWriter,
    carry: list[dict[str, Any]],
    *,
    turn_id: str,
    host: Any | None = None,
    ep_dir: Path | None = None,
) -> None:
    """在发送 `steer_delivered` 之前预校验并按 12 处上限分批，绝不静默截断，也不在失效/退出窗口丢失消息。"""
    if not carry:
        return

    def _return_all_on_exit() -> None:
        with slots.get("steer_lock") or contextlib.nullcontext():
            slots["in_flight"] = False
        writer.send({"t": "steer_returned", "items": carry})

    if slots.get("shutdown") or slots.get("eof"):
        _return_all_on_exit()
        return

    from pipeline.agent import vision

    limit = vision.MAX_REGION_COMMENTS_PER_MESSAGE
    deliver_candidates: list[dict[str, Any]] = []
    overflow_items: list[dict[str, Any]] = []
    annot_total = 0
    for item in carry:
        raw = item.get("annotations")
        count = len(raw) if isinstance(raw, list) else 0
        if overflow_items:
            overflow_items.append(item)
            continue
        if count > 0 and deliver_candidates and annot_total + count > limit:
            overflow_items.append(item)
            continue
        deliver_candidates.append(item)
        annot_total += count

    ready_items: list[dict[str, Any]] = []
    failed_items: list[dict[str, Any]] = []
    fail_reasons: list[str] = []
    pre_resolved: list[dict[str, Any]] = []

    try:
        for item in deliver_candidates:
            if slots.get("shutdown") or slots.get("eof"):
                _return_all_on_exit()
                return
            raw = item.get("annotations")
            if not raw or host is None:
                ready_items.append(item)
                continue
            try:
                resolved = vision.resolve_annotations(raw, repo_root=host.root, ep_dir=ep_dir)
            except (ValueError, PermissionError, FileNotFoundError, OSError, RuntimeError) as exc:
                failed_items.append(item)
                fail_reasons.append(str(exc))
                continue
            for entry in resolved:
                entry["index"] = len(pre_resolved) + 1
                pre_resolved.append(entry)
            ready_items.append(item)
    except KeyboardInterrupt:
        # P1-1：同步解码期间收到 shutdown/EOF/SIGTERM 的 SIGINT，绝不带 traceback 崩进程，原样退回排队消息
        _return_all_on_exit()
        return

    # P1-2：锁内再次复查 shutdown/eof，防止在解码窗口内关停后发出虚假 steer_delivered 导致消息永久消失
    with slots.get("steer_lock") or contextlib.nullcontext():
        if slots.get("shutdown") or slots.get("eof"):
            slots["in_flight"] = False
            closing = True
        else:
            closing = False
    if closing:
        writer.send({"t": "steer_returned", "items": carry})
        return

    if failed_items:
        detail = "；".join(fail_reasons[:2])
        if len(fail_reasons) > 2:
            detail += f" 等 {len(fail_reasons)} 条"
        writer.send({
            "t": "notice",
            "level": "warn",
            "code": "annotations_error",
            "text": f"排队消息中的图片批注校验失败（{detail}），已原样退回输入框，请检查后重发。",
        })
    if overflow_items:
        total_all = sum(len(i.get("annotations") or []) for i in carry if isinstance(i.get("annotations"), list))
        writer.send({
            "t": "notice",
            "level": "warn",
            "code": "annotations_split",
            "text": f"排队消息累计含 {total_all} 处图片批注，超过单轮 {limit} 处上限；超出的排队消息已原样退回输入框，未丢弃。",
        })

    return_items = [*failed_items, *overflow_items]
    if return_items:
        writer.send({"t": "steer_returned", "items": return_items})

    if ready_items:
        writer.send({"t": "steer_delivered", "turn_id": turn_id, "ids": [i["id"] for i in ready_items]})
        next_frame = _merge_carry_frame(ready_items)
        if next_frame.get("annotations"):
            next_frame["_from_carry"] = True
        if pre_resolved:
            next_frame["_pre_resolved"] = pre_resolved
        slots["out"].put(("user_message", next_frame, None))
        return

    # 全部候选项都校验失败：没有下一回合可跑，释放 in_flight（若期间又排进新消息则继续递归处理）
    new_leftovers = _claim_in_flight_leftovers(slots)
    if new_leftovers:
        _dispatch_in_flight_leftovers(slots, writer, new_leftovers, host=host, ep_dir=ep_dir)


def _run_turn(host, writer, slots, messages, tracker, ep_dir, frame, rid) -> int:
    """跑一轮（§4.7）：turn_started → run_turn → turn_finished → stop_points 恰好一帧。"""
    import secrets

    from pipeline.agent import vision
    from pipeline.agent.resolver import scope_of
    from pipeline.status import inspect_episode

    resolved_annotations: list[dict[str, Any]] | None = frame.get("_pre_resolved")
    if resolved_annotations is None and frame.get("annotations"):
        try:
            resolved_annotations = vision.resolve_annotations(
                frame["annotations"], repo_root=host.root, ep_dir=ep_dir,
            )
        except KeyboardInterrupt:
            # P1-1：解码期间收到 shutdown/EOF/SIGTERM，优雅释放 in_flight 交回主循环发 bye
            if not (slots.get("shutdown") or slots.get("eof")) and not frame.get("_from_carry"):
                err_frame: dict[str, Any] = {"t": "error", "code": "E_BAD_REQUEST", "message": "批注图片读取被中断"}
                if rid:
                    err_frame["rid"] = rid
                writer.send(err_frame)
            _release_in_flight(slots, writer, host=host, ep_dir=ep_dir)
            return 0
        except (ValueError, PermissionError, FileNotFoundError, OSError, RuntimeError) as exc:
            # P1-4：仅内部 carry 帧发 notice；省略可选 rid 的外部 user_message 仍遵守协议发 E_BAD_REQUEST
            if frame.get("_from_carry"):
                writer.send({
                    "t": "notice",
                    "level": "warn",
                    "code": "annotations_error",
                    "text": f"图片区域批注校验失败：{exc}",
                })
            else:
                err_frame = {"t": "error", "code": "E_BAD_REQUEST", "message": str(exc)}
                if rid:
                    err_frame["rid"] = rid
                writer.send(err_frame)
            _release_in_flight(slots, writer, host=host, ep_dir=ep_dir)
            return 0

    turn_id = secrets.token_hex(8)
    slots["turn_id"] = turn_id
    slots["closed_requests"] = set()  # 「已关闭请求号」每回合清零，不让它无限长
    idea = ep_dir is None
    # D81：企划会话没有期状态、没有停机点（与 idea 同口径发空 stop_points，S9-R4），scope 固定 project
    proj = host.session_kind == "project"
    status = None if idea or proj else inspect_episode(ep_dir)
    override = None if idea or proj else slots.get("scope_override")
    if override:
        host.set_scope_override(override)
    scope = "idea" if idea else "project" if proj else (override or scope_of(status))
    writer.send({"t": "turn_started", "turn_id": turn_id, **({"rid": rid} if rid else {})})

    # idea 也是主会话、落盘（Spec 18 §3.1）；落盘与否只看 host 有没有租约
    session = host.session(persist=True, scope_mode=scope)
    # D79：本回合的排队消息出口（工具循环在工具批之后取）与送达通知
    host.steer_source = lambda: _resolve_steer_items(
        _take_steer(slots), repo_root=host.root, ep_dir=getattr(host, "ep_dir", ep_dir), writer=writer,
    )
    host.on_steer_delivered = lambda ids: writer.send(
        {"t": "steer_delivered", "turn_id": turn_id, "ids": list(ids)}
    )
    outcome: dict[str, Any] = {}
    carry: list[dict[str, Any]] = []
    try:
        outcome = session.run_turn(
            frame["text"], messages=messages, scope=scope, status=status,
            tracker=tracker, root=host.root, turn_id=turn_id,
            annotations=resolved_annotations,
        )
    finally:
        host.steer_source = None
        host.on_steer_delivered = None
        # 锁内取走剩余排队并决定 in_flight：放开锁之后到达的消息走正常的新回合路径，不会两头落空
        with slots.get("steer_lock") or contextlib.nullcontext():
            leftovers = _take_steer_unlocked(slots)
            if (
                leftovers and outcome.get("stopped") == "done"
                and not slots.get("shutdown") and not slots.get("eof")
            ):
                carry = leftovers  # 正常收工：剩余排队合成下一回合，in_flight 保持为真
            else:
                slots["in_flight"] = False
            slots["turn_id"] = None
        if leftovers and not carry:
            # 中断 / 出错 / 检查点停：没送出去的消息退回输入框（Pi：abort 把排队还给编辑器）
            writer.send({"t": "steer_returned", "items": leftovers})

    bound_ep = getattr(host, "ep_dir", None)
    if ep_dir is None and bound_ep is not None:
        ep_dir = bound_ep
        idea = False
        slots["scope_override"] = None
        status = inspect_episode(ep_dir)
        scope = "creative"
    final = outcome.get("final") or {}
    text = str(final.get("content") or "")
    final_step = int(outcome.get("final_step") or outcome.get("llm_calls") or 1)
    if text:
        kind = "wrapup" if outcome.get("stopped") not in (None, "done") and outcome.get("wrapup") == "ok" else "answer"
        writer.send({"t": "assistant", "turn_id": turn_id, "kind": kind, "text": text, "step": final_step})
    if outcome.get("local_note"):
        writer.send({
            "t": "assistant",
            "turn_id": turn_id,
            "kind": "local_note",
            "text": str(outcome["local_note"]),
            "step": final_step + 1,
        })
    if outcome.get("stopped") == "blocked":
        # N52/D52：桌面端原先只收到 turn_finished{blocked}，看不到原因。只给模式名，不给请求体
        writer.send({"t": "notice", "level": "error", "code": "egress_blocked",
                     "text": _egress_blocked_text(str(outcome.get("error") or ""))})
    elif outcome.get("stopped") == "error" and outcome.get("error"):
        # 原先只发 turn_finished{stopped: error}，桌面端只看得到「0 次模型调用」看不到原因（2026-10-13：
        # 模型名在代理侧失效，连败三轮无从排查）。报错原文脱敏、截断后照给
        from pipeline.agent.tools import turn_error_text

        rolled = "本轮已回滚，消息没有送到模型，修好后重发即可" if outcome.get("rollback") else "本轮已停止"
        writer.send({"t": "notice", "level": "error", "code": "turn_failed",
                     "text": f"{rolled}。报错：{turn_error_text(outcome.get('error'), host.root)}"})
    thoughts_tok = _opt_int(outcome.get("thoughts_tokens"))
    writer.send({
        "t": "turn_finished",
        "turn_id": turn_id,
        "stopped": outcome.get("stopped", "error"),
        "llm_calls": outcome.get("llm_calls", 0),
        "tool_calls": outcome.get("tool_calls_made", 0),
        "tool_executions": outcome.get("tool_executions", 0),
        "duplicates_rejected": outcome.get("duplicates_rejected", 0),
        "checkpoints": outcome.get("checkpoints", 0),
        "wrapup": outcome.get("wrapup", "none"),
        "duration_s": round(float(outcome.get("elapsed_s", 0.0)), 3),
        "prompt_chars": outcome.get("prompt_chars", 0),
        "prompt_tokens": outcome.get("prompt_tokens"),  # D56：服务商给的输入 token；拿不到为 None
        "lookups": outcome.get("lookups"),  # D48 ①：本回合查证调用按类计数；本地指令等无模型回合为 None
        # D62 人裁决②：本回合自动压缩过 → desktop 读数改显示「压缩后（压缩前峰值）」
        "compacted": bool(outcome.get("compacted")),
        "tokens_before": outcome.get("tokens_before"),
        "tokens_after": outcome.get("tokens_after"),
        "context_window": _context_window(host, ep_dir, status, scope),
        # D173（1A）：服务商报告的思考 token（如 Google thoughtsTokenCount）；拿不到时不带此条件键
        **({"thoughts_tokens": thoughts_tok} if thoughts_tok is not None else {}),
    })
    # 「收尾后」区（§2.2 状态表）：中断落在这里只置标志、不抛（回合内已无事可中断）。
    with host.interrupt.absorbed():
        if idea or proj:
            # S9-R4：每回合恰好一帧 stop_points、带本回合 turn_id；idea 没有期目录、企划会话不处理停机点
            writer.send({"t": "stop_points", "items": [], "turn_id": turn_id})
        else:
            _ensure_pending(ep_dir, status)
            _send_stop_points(writer, ep_dir, turn_id)
    title_source = str(frame.get("text") or "").strip()
    if not title_source and resolved_annotations:
        title_source = vision.format_annotations_text(resolved_annotations)
    _maybe_title(host, writer, slots, title_source, text, outcome.get("stopped"), scope)
    if host.interrupt.clear_dropped():
        writer.send({"t": "notice", "level": "info", "code": "interrupt_dropped",
                     "text": "回合已结束，这次中断被丢弃（未带进空闲态）。"})
    if carry:
        # D79：模型收工那一刻才到的排队消息（工具循环最后一次 drain 之后）——先校验再送达或退回，不截断不蒸发
        _dispatch_carry_items(slots, writer, carry, turn_id=turn_id, host=host, ep_dir=ep_dir)
    return 0


def _maybe_title(host, writer: FrameWriter, slots: dict[str, Any], user_text: str, answer: str, stopped: Any, scope: str) -> None:
    """D80 R1：会话首个正常结束的回合之后，后台线程请模型起名，成功则落盘并发 `session_title` 帧。

    只起一次（本进程按 sid 记）；标题文件里已有该 sid 的记录（起过名或人改过名）就不起。线程不碰会话记录、
    不进 messages、不计模型调用与检查点；新线程的 contextvars 是空上下文，`llm._LAST_USAGE` 不会串到主回合读数。
    任何失败静默：侧栏保留首条消息兜底名（R1.2）。继续会话时同理——旧会话还没名字，接上后的首个回合给它补一个。
    """
    if stopped != "done" or not answer.strip() or not user_text.strip() or host.sid is None or host.log_dir is None:
        return
    sid = str(host.sid)
    tried: set[str] = slots.setdefault("titled", set())
    if sid in tried:
        return
    tried.add(sid)
    from pipeline.agent import session_titles

    if sid in session_titles.load(host.log_dir):
        return
    log_dir, root = host.log_dir, host.root
    config = host.effective_llm_config(root)   # D91：起标题也用本会话的模型

    def work() -> None:
        title = session_titles.generate(user_text, answer, root, scope, config=config)
        if title is None:
            return
        target_dir = getattr(host, "log_dir", None) or log_dir
        try:
            if session_titles.write(target_dir, sid, title, "generated"):
                writer.send({"t": "session_title", "sid": sid, "title": title, "source": "generated"})
        except (OSError, session_titles.TitlesBroken, ValueError):
            return  # 落不了盘 / 管道已关（进程在退出）：没有新名而已

    thread = threading.Thread(target=work, name="ava-session-title", daemon=True)
    slots["title_thread"] = thread  # 测试据此等线程跑完；生产不 join（守护线程，进程退出即弃）
    thread.start()


def _take_steer_unlocked(slots: dict[str, Any]) -> list[dict[str, str]]:
    items = list(slots.get("steer") or [])
    if items:
        slots["steer"].clear()
    return items


def _claim_in_flight_leftovers(slots: dict[str, Any]) -> list[dict[str, str]]:
    """锁内取走排队消息；无待顺延消息或已 shutdown/eof 时释放 in_flight（否则保持 in_flight=True 待本轮收尾后衔接下一轮）。"""
    with slots.get("steer_lock") or contextlib.nullcontext():
        leftovers = _take_steer_unlocked(slots)
        if not leftovers or slots.get("shutdown") or slots.get("eof"):
            slots["in_flight"] = False
    return leftovers


def _dispatch_in_flight_leftovers(
    slots: dict[str, Any],
    writer: FrameWriter,
    leftovers: list[dict[str, Any]],
    *,
    host: Any | None = None,
    ep_dir: Path | None = None,
) -> None:
    """在当前回合的 turn_finished / stop_points 发完之后再发 steer_delivered 或 steer_returned（与 _run_turn 口径一致）。"""
    if leftovers and not slots.get("shutdown") and not slots.get("eof"):
        _dispatch_carry_items(slots, writer, leftovers, turn_id="", host=host, ep_dir=ep_dir)
    elif leftovers:
        writer.send({"t": "steer_returned", "items": leftovers})


def _release_in_flight(
    slots: dict[str, Any],
    writer: FrameWriter,
    *,
    host: Any | None = None,
    ep_dir: Path | None = None,
) -> None:
    """命令回合结束（D79）：期间排进来的消息没有工具循环可送达，合成一条新回合消息开跑。"""
    leftovers = _claim_in_flight_leftovers(slots)
    _dispatch_in_flight_leftovers(slots, writer, leftovers, host=host, ep_dir=ep_dir)


def _take_steer(slots: dict[str, Any]) -> list[dict[str, str]]:
    """D79：取走全部排队消息（Pi 的 steeringMode="all"：一次全部送达）。"""
    with slots.get("steer_lock") or contextlib.nullcontext():
        return _take_steer_unlocked(slots)


def _run_command(
    host, writer, slots, frame: dict[str, Any], rid: str | None,
    *, messages=None, tracker=None, ep_dir=None,
) -> None:
    name = frame["name"]
    if name == "compact":
        _run_compact(host, writer, slots, rid, messages, tracker, ep_dir)
        return
    if name in MODEL_COMMANDS:
        _run_model_command(host, writer, frame, rid)
        return
    if name == "scope":
        value = None if frame.get("arg") in (None, "auto") else frame.get("arg")
        slots["scope_override"] = value
        host.set_scope_override(value)
        writer.send({"t": "command_result", "name": "scope", "ok": True,
                     "text": "已切回自动推导" if value is None else f"已切换到 {value} scope",
                     **({"rid": rid} if rid else {})})
        target_ep = ep_dir if ep_dir is not None else host.ep_dir
        if target_ep is not None and host.session_kind != "project":
            from pipeline.status import inspect_episode
            _send_model_config(writer, host, target_ep, inspect_episode(target_ep))
        return
    session = host.session(persist=False, scope_mode="creative")
    try:
        ok, text = session.memory_ack(str(frame.get("target") or "global"))
    except Exception as exc:  # 记忆层任何失败都如实回传，不假装成功
        writer.send({"t": "command_result", "name": "memory_ack", "ok": False,
                     "text": f"{type(exc).__name__}: {exc}", **({"rid": rid} if rid else {})})
        return
    writer.send({"t": "command_result", "name": "memory_ack", "ok": bool(ok), "text": text,
                 **({"rid": rid} if rid else {})})


COMPACT_COMMAND = "/compact"


def _context_window(host, ep_dir, status, scope: str | None = None) -> int | None:
    # 延迟 import：协议进程 fd 隔离（main ②）必须先于任何 pipeline.* import（同 _send_history）
    from pipeline import paths
    from pipeline.agent.compact import context_window

    if scope is None:
        scope = "idea" if ep_dir is None else _scope_of(status)
    try:
        # D91：分母按本会话实际模型查（换过模型就换窗口；表里没有就不显示）
        return context_window(scope, paths.ROOT, config=host.effective_llm_config(paths.ROOT))
    except Exception:  # 读数分母是显示用的旁路：取不到就不显示，不许拖垮回合
        return None


# ---- D91：/model、/thinking ----

MODEL_COMMANDS = frozenset({"models", "model", "thinking"})


def _is_model_command(text: str) -> bool:
    from pipeline.agent import auth
    from pipeline.agent.model_switch import is_command

    return is_command(text) or auth.is_auth_slash_command(text)


def _session_scope(host, ep_dir, status) -> str:
    if ep_dir is None:
        return "idea"
    if host.session_kind == "project":
        return "project"
    if getattr(host, "scope_override", None):
        return str(host.scope_override)
    return _scope_of(status) if status is not None else "creative"


def _model_info(host, ep_dir, status) -> dict[str, Any]:
    """`{model, reasoning_effort, model_source, effort_source}`：本会话实际用的（默认配置叠本会话设置）。"""
    from pipeline import paths
    from pipeline.agent import llm, model_switch

    purpose = llm.purpose_for_scope(_session_scope(host, ep_dir, status))
    try:
        base_cfg = llm.load_llm_config(paths.ROOT)
        if base_cfg is None and host.model_override.model:
            base_cfg = host.effective_llm_config(paths.ROOT)
        return model_switch.describe(base_cfg, host.model_override, purpose)
    except Exception:  # 显示用的旁路：取不到就如实给空
        return {"model": None, "reasoning_effort": None, "model_source": "default", "effort_source": "default"}


def _send_model_config(writer, host, ep_dir, status) -> None:
    writer.send({"t": "model_config", **_model_info(host, ep_dir, status)})
    if host.model_override_warning:
        writer.send({"t": "notice", "level": "warn", "code": "model_override",
                     "text": host.model_override_warning})
        host.model_override_warning = None


def _apply_model_line(host, ep_dir, status, line: str) -> tuple[bool, str]:
    """跑一条 `/model …` / `/thinking …` / `/login …` / `/logout …`：返回 (ok, 回显文字)。"""
    from dataclasses import replace as dc_replace
    from pipeline import paths
    from pipeline.agent import auth
    from pipeline.agent import compact as cp
    from pipeline.agent import llm, model_switch

    if auth.is_auth_slash_command(line):
        ok, text, logged_out = auth.run_auth_command(line, root=paths.ROOT)
        if ok and logged_out and host.model_override.model and host.model_override.model.startswith(f"{logged_out}/"):
            host.set_model_override(dc_replace(host.model_override, model=None))
            text += "\n本会话已切回默认模型"
        return ok, text

    scope = _session_scope(host, ep_dir, status)
    purpose = llm.purpose_for_scope(scope)
    cfg = llm.load_llm_config(paths.ROOT)
    try:
        new, text = model_switch.run_command(line, cfg, host.model_override, purpose, root=paths.ROOT)
    except model_switch.ModelSwitchError as exc:
        return False, str(exc)
    if new != host.model_override:
        host.set_model_override(new)
        eff_after = cfg
        if eff_after is None and new.model:
            try:
                eff_after = host.effective_llm_config(paths.ROOT)
            except llm.LLMError:
                eff_after = None
        model = model_switch.describe(eff_after, new, purpose)["model"]
        if model:
            try:
                known = cp.load_compact_config(paths.ROOT).window_for(model) is not None
            except cp.CompactConfigError:
                known = True   # 窗口表坏了另有提示，这里不重复
            if not known:
                text += f"\n注意：config/agent/compact.json 的窗口表里没有 {model}，读数不显示分母、自动压缩不可用（不猜窗口）。"
    return True, text


def _run_model_command_turn(host, writer, slots, messages, ep_dir, text: str, rid) -> int:
    """对话框发 `/model…` / `/thinking…`：照压缩回合发 turn_started → notice → turn_finished，
    host 的发送确认与运行态照旧可用。不进模型、不落 user 消息。"""
    import secrets
    import time

    from pipeline.status import inspect_episode

    turn_id = secrets.token_hex(8)
    slots["turn_id"] = turn_id
    writer.send({"t": "turn_started", "turn_id": turn_id, **({"rid": rid} if rid else {})})
    started = time.monotonic()
    status = None if ep_dir is None or host.session_kind == "project" else inspect_episode(ep_dir)
    leftovers: list[dict[str, str]] = []
    try:
        ok, reply = _apply_model_line(host, ep_dir, status, text)
    except Exception as exc:  # 任何失败都如实告诉人，不假装换过
        ok, reply = False, f"{type(exc).__name__}: {exc}"
    finally:
        leftovers = _claim_in_flight_leftovers(slots)
        slots["turn_id"] = None
    writer.send({"t": "notice", "level": "info" if ok else "warn",
                 "code": "model" if ok else "model_err", "text": reply})   # 代号短：对话流的代号列窄
    _send_model_config(writer, host, ep_dir, status)
    scope = _session_scope(host, ep_dir, status)
    writer.send({
        "t": "turn_finished",
        "turn_id": turn_id,
        "stopped": "command",
        "llm_calls": 0, "tool_calls": 0, "tool_executions": 0, "duplicates_rejected": 0, "checkpoints": 0,
        "wrapup": "none",
        "duration_s": round(time.monotonic() - started, 3),
        "prompt_chars": sum(len(str(m.get("content") or "")) for m in messages if isinstance(m, dict)),
        "prompt_tokens": None,
        "lookups": None,
        "compacted": False,
        "tokens_before": None,
        "tokens_after": None,
        "context_window": _context_window(host, ep_dir, status, scope),
    })
    with host.interrupt.absorbed():
        if ep_dir is None or host.session_kind == "project":
            writer.send({"t": "stop_points", "items": [], "turn_id": turn_id})
        else:
            _ensure_pending(ep_dir, status)
            _send_stop_points(writer, ep_dir, turn_id)
    _dispatch_in_flight_leftovers(slots, writer, leftovers, host=host, ep_dir=ep_dir)
    host.interrupt.clear_dropped()
    return 0


def _run_model_command(host, writer, frame: dict[str, Any], rid) -> None:
    """command{models | model | thinking}（D91，桌面端按钮）：结果走 command_result。

    `models` 额外带 `items`（代理的模型列表）与 `current`；切换成功后补一帧 model_config。
    """
    from pipeline import paths
    from pipeline.agent import llm, model_switch
    from pipeline.status import inspect_episode

    tail = {"rid": rid} if rid else {}
    name = frame["name"]
    ep_dir = host.ep_dir
    status = None if ep_dir is None or host.session_kind == "project" else inspect_episode(ep_dir)
    if name == "models":
        from pipeline.agent import auth

        cfg = llm.load_llm_config(paths.ROOT)
        try:
            if cfg is None:
                model_sources = auth.list_authenticated_model_sources(paths.ROOT, refresh=True)
                items = list(model_sources.keys())
                if not items:
                    raise model_switch.ModelSwitchError("LLM 不可用（缺配置或密钥）")
            else:
                items, model_sources = model_switch.list_models_with_sources(cfg, root=paths.ROOT)
        except model_switch.ModelSwitchError as exc:
            writer.send({"t": "command_result", "name": name, "ok": False, "text": str(exc), **tail})
            return
        info = _model_info(host, ep_dir, status)
        cur_model = info.get("model")
        active_source = (
            model_sources.get(cur_model)
            if isinstance(cur_model, str)
            else None
        ) or model_switch.describe_model_source(
            cur_model if isinstance(cur_model, str) else None,
            base_url=cfg.base_url if cfg is not None else None,
            root=paths.ROOT,
        )
        writer.send({"t": "command_result", "name": name, "ok": True, "text": f"{len(items)} 个模型",
                     "items": items,
                     "efforts": list(model_switch.supported_efforts(info.get("model"))),
                     "model_efforts": model_switch.efforts_map_for_models(items),
                     "model_sources": model_sources,
                     **({"active_model_source": active_source} if active_source else {}),
                     **info, **tail})
        return
    arg = str(frame.get("arg") or "").strip()
    if not arg:
        writer.send({"t": "command_result", "name": name, "ok": False, "text": f"{name} 需要 arg", **tail})
        return
    ok, text = _apply_model_line(host, ep_dir, status, f"/{name} {arg}")
    # D148：check_model 放行未知模型时留下的提醒透传给 UI（popover 显示一行 warn，不阻断）
    writer.send({"t": "command_result", "name": name, "ok": ok, "text": text,
                 **({"warn": model_switch.last_warn} if ok and model_switch.last_warn else {}), **tail})
    if ok:
        _send_model_config(writer, host, ep_dir, status)


def _run_compact_turn(host, writer, slots, messages, tracker, ep_dir, rid) -> int:
    """对话框发 `/compact`：走一个「压缩回合」——turn_started → 压缩（notice）→ turn_finished → stop_points。

    这样 host 的发送确认、运行态、停止按钮全部照旧可用：停止 = interrupt → 摘要器调用被中断 → 历史不动。
    turn_finished 的 `prompt_tokens` 为 None（回合之间没有服务商实测）、`prompt_chars` 给压缩后的正文字数，
    读数如实退回「约 N 字」口径，直到下一回合拿到实测。
    """
    import secrets
    import time

    from pipeline.agent.status_card import build_status_card
    from pipeline.status import inspect_episode

    turn_id = secrets.token_hex(8)
    slots["turn_id"] = turn_id
    writer.send({"t": "turn_started", "turn_id": turn_id, **({"rid": rid} if rid else {})})
    started = time.monotonic()
    idea = ep_dir is None
    proj = host.session_kind == "project"
    status = None if idea or proj else inspect_episode(ep_dir)
    override = None if idea or proj else slots.get("scope_override")
    scope = "idea" if idea else "project" if proj else (override or _scope_of(status))
    leftovers: list[dict[str, str]] = []
    try:
        card = None if idea else _session_card(host, ep_dir, status, scope)
        session = host.session(persist=True, scope_mode=scope)
        result = session.compact(messages, tracker=tracker, root=host.root, scope=scope, status_card=card)
    except Exception as exc:  # 任何失败都如实告诉人，不假装压过
        result = {"ok": False, "text": f"{type(exc).__name__}: {exc}"}
    finally:
        leftovers = _claim_in_flight_leftovers(slots)
        slots["turn_id"] = None
    ok = bool(result.get("ok"))
    if not ok:
        writer.send({"t": "notice", "level": "warn", "code": "compact_skipped",
                     "text": f"压缩未执行：{result.get('text', '')}"})
    writer.send({
        "t": "turn_finished",
        "turn_id": turn_id,
        "stopped": "compacted" if ok else "not_compacted",
        "llm_calls": 1 if ok else 0,
        "tool_calls": 0, "tool_executions": 0, "duplicates_rejected": 0, "checkpoints": 0,
        "wrapup": "none",
        "duration_s": round(time.monotonic() - started, 3),
        "prompt_chars": sum(len(str(m.get("content") or "")) for m in messages if isinstance(m, dict)),
        "prompt_tokens": None,
        "lookups": None,
        "compacted": ok,
        "tokens_before": result.get("tokens_before"),
        "tokens_after": result.get("tokens_after"),
        "context_window": _context_window(host, ep_dir, status, scope),
    })
    with host.interrupt.absorbed():
        if idea or proj:
            writer.send({"t": "stop_points", "items": [], "turn_id": turn_id})
        else:
            _ensure_pending(ep_dir, status)
            _send_stop_points(writer, ep_dir, turn_id)
    _dispatch_in_flight_leftovers(slots, writer, leftovers, host=host, ep_dir=ep_dir)
    host.interrupt.clear_dropped()
    return 0


def _run_compact(host, writer, slots, rid, messages, tracker, ep_dir) -> None:
    """command{compact}（D62 PR2）：回合之间手动压缩主会话。结果走 command_result，过程走 notice。"""
    from pipeline.agent.status_card import build_status_card
    from pipeline.status import inspect_episode

    tail = {"rid": rid} if rid else {}
    if messages is None or tracker is None:
        writer.send({"t": "command_result", "name": "compact", "ok": False,
                     "text": "主会话尚未就绪", **tail})
        return
    idea = ep_dir is None
    proj = host.session_kind == "project"
    status = None if idea or proj else inspect_episode(ep_dir)
    override = None if idea or proj else slots.get("scope_override")
    scope = "idea" if idea else "project" if proj else (override or _scope_of(status))
    card = None if idea else _session_card(host, ep_dir, status, scope)
    session = host.session(persist=True, scope_mode=scope)
    try:
        result = session.compact(messages, tracker=tracker, root=host.root, scope=scope, status_card=card)
    except Exception as exc:  # 任何失败都如实回传，不假装压过
        writer.send({"t": "command_result", "name": "compact", "ok": False,
                     "text": f"{type(exc).__name__}: {exc}", **tail})
        return
    text = result.get("text") or (
        f"已压缩 {result.get('compacted')} 条，保留近期 {result.get('kept')} 条"
        if result.get("ok") else "压缩未执行"
    )
    writer.send({"t": "command_result", "name": "compact", "ok": bool(result.get("ok")), "text": text, **tail})


if __name__ == "__main__":
    raise SystemExit(main())
