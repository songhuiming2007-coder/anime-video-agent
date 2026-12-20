// ADR-0033：create_episode 批准改名放行与 episode_bound 活会话原地重键单测。
import { describe, expect, it } from "vitest";
import type { OutFrame } from "../../src/shared/convFrames";
import type { Envelope } from "../../src/shared/protocol";
import type { SessionProc } from "../../src/host/spawner";
import { isFeedbackAllowedForDecision, type EpisodeBoundEvent } from "../../src/host/episodeBind";
import { SessionManager } from "../../src/host/sessions";

class FakeProc implements SessionProc {
  pid = 5151;
  writes: string[] = [];
  private out: ((b: Buffer) => void)[] = [];
  private exitFns: ((c: number | null, s: string | null) => void)[] = [];
  write(line: string): void {
    this.writes.push(line);
  }
  onStdout(fn: (b: Buffer) => void): void {
    this.out.push(fn);
  }
  onStderr(): void {}
  onExit(fn: (c: number | null, s: string | null) => void): void {
    this.exitFns.push(fn);
  }
  signal(): void {}
  feed(frame: Record<string, unknown>, sid: string | null = "aaaabbbbccccdddd"): void {
    for (const fn of this.out) fn(Buffer.from(`${JSON.stringify({ v: 1, sid, seq: 1, ...frame })}\n`));
  }
  exit(code: number | null): void {
    for (const fn of this.exitFns) fn(code, null);
  }
}

describe("ADR-0033 episodeBind", () => {
  it("仅允许 create_episode 在 approve 时携带微调期名 feedback，其余工具仍拒绝", () => {
    const createReq = {
      v: 1,
      t: "request",
      seq: 1,
      sid: "s1",
      request_id: "r1",
      kind: "tool_call",
      fields: { tool: "create_episode", args: { name: "2026-12-20-x" } },
      options: ["approve", "reject"],
      feedback_allowed: true,
    } as unknown as OutFrame;
    const bashReq = {
      ...createReq,
      fields: { tool: "bash", args: { command: "rm a" } },
    } as unknown as OutFrame;

    expect(isFeedbackAllowedForDecision(createReq, "approve")).toBe(true);
    expect(isFeedbackAllowedForDecision(createReq, "reject")).toBe(true);
    expect(isFeedbackAllowedForDecision(bashReq, "approve")).toBe(false);
    expect(isFeedbackAllowedForDecision(bashReq, "reject")).toBe(true);
  });

  it("SessionManager：批准 create_episode 可带改名，收到 episode_bound 后原地重键并续流", async () => {
    const pushes: Envelope[] = [];
    const boundEvents: EpisodeBoundEvent[] = [];
    let proc!: FakeProc;
    const mgr = new SessionManager({
      spawnSession: () => {
        proc = new FakeProc();
        queueMicrotask(() =>
          proc.feed({
            t: "ready",
            episode: null,
            scope: "idea",
            continue_status: "new",
            llm: "ok",
            degrade_reason: null,
            code_freeze_ok: true,
            history_count: 0,
            session_bytes: 0,
            other_sessions: [],
            resume_prompt_tokens: null,
            resume_prompt_chars: null,
            context_window: null,
            session_kind: "idea",
            project: null,
            model: "fake",
            reasoning_effort: null,
            model_source: "default",
            effort_source: "default",
          }),
        );
        return proc;
      },
      resolveKey: async () => ({ name: "K", value: "V" }),
      resolveWebKeys: async () => ({}),
      now: () => 100,
      bootId: "boot1",
      push: (e) => pushes.push(e),
      diag: () => undefined,
      blocked: () => false,
      repoRoot: () => "/repo",
      isActive: () => false,
      canReadApprovals: () => false,
      listProxyModels: async () => ({ ok: false, text: "no" }),
      killGroup: () => undefined,
      groupAlive: () => false,
      changed: () => undefined,
      onEpisodeBound: (evt) => {
        boundEvents.push(evt);
        return `/repo/data/episodes/${evt.epKey}`;
      },
      timing: { readyMs: 2000, coalesceMs: 0, settleMs: 60_000, sendAckMs: 1000, answerAckMs: 1000, endWaitMs: 50, killGraceMs: 50 },
    });

    const sendPromise = mgr.send("idea", { key: "idea", epKey: null, abs: null, mode: "idea" }, "选2直接建期");
    await new Promise((r) => setTimeout(r, 10));
    const userSent = JSON.parse(proc.writes[0]);
    proc.feed({ t: "turn_started", turn_id: "t1", rid: userSent.rid });
    await sendPromise;

    // 收到 bash 请求卡时，approve 带 feedback 必须被拒
    proc.feed({
      t: "request",
      request_id: "req-bash",
      kind: "tool_call",
      turn_id: "t1",
      title: "bash",
      card_text: "rm x",
      fields: { tool: "bash", args: { command: "rm x" } },
      options: ["approve", "reject"],
      feedback_allowed: true,
    });
    await expect(mgr.answer("idea", "req-bash", "approve", "不应允许")).rejects.toThrow("不支持附加反馈说明");
    proc.feed({ t: "request_closed", request_id: "req-bash", reason: "voided", decision: null });

    // 收到 create_episode 请求卡，人在卡上微调期名并点批准
    proc.feed({
      t: "request",
      request_id: "req-create",
      kind: "tool_call",
      turn_id: "t1",
      title: "工具审查: create_episode",
      card_text: "建议期名: 2026-12-20-初版名",
      fields: { tool: "create_episode", args: { name: "2026-12-20-初版名" } },
      options: ["approve", "reject"],
      feedback_allowed: true,
    });
    const ansPromise = mgr.answer("idea", "req-create", "approve", "2026-12-20-尼古喵喵-人定稿");
    const ansSent = JSON.parse(proc.writes[proc.writes.length - 1]);
    expect(ansSent.decision).toBe("approve");
    expect(ansSent.feedback).toBe("2026-12-20-尼古喵喵-人定稿");
    proc.feed({ t: "request_closed", request_id: "req-create", reason: "answered", decision: "approve", rid: ansSent.rid });
    await ansPromise;

    // 核心发出 episode_bound，随后同一回合继续产出工具结果与 turn_finished
    proc.feed({
      t: "episode_bound",
      episode: "2026-12-20-尼古喵喵-人定稿",
      session_kind: "episode",
      scope: "creative",
      migrated: true,
      messages: 4,
    });
    proc.feed({
      t: "tool",
      turn_id: "t1",
      phase: "end",
      index: 0,
      name: "create_episode",
      summary: "2026-12-20-尼古喵喵-人定稿",
      ok: true,
      observation: null,
      duplicate: false,
    });
    proc.feed({
      t: "turn_finished",
      turn_id: "t1",
      stopped: "done",
      llm_calls: 2,
      tool_calls: 1,
      tool_executions: 1,
      duplicates_rejected: 0,
      checkpoints: 0,
      wrapup: "none",
      duration_s: 1,
      prompt_chars: 100,
      prompt_tokens: null,
      lookups: null,
      compacted: false,
      tokens_before: null,
      tokens_after: null,
      context_window: null,
    });

    expect(boundEvents).toEqual([
      { epKey: "2026-12-20-尼古喵喵-人定稿", migrated: true, sid: "aaaabbbbccccdddd", messages: 4 },
    ]);
    expect(mgr.snapshot("idea").phase).toBe("none");
    const epSnap = mgr.snapshot("ep:2026-12-20-尼古喵喵-人定稿");
    expect(epSnap.phase).toBe("idle");
    expect(epSnap.sid).toBe("aaaabbbbccccdddd");
    expect(epSnap.entries.some((e) => e.k === "frame" && e.frame.t === "tool" && e.frame.name === "create_episode")).toBe(true);
    expect(epSnap.entries.some((e) => e.k === "frame" && e.frame.t === "turn_finished")).toBe(true);

    // 确认推给 renderer 的 delta 都落在新的 convKey 上且从 seq=1 单调递增
    const epDeltas = pushes.filter((p) => p.kind === "push" && p.topic === "conv.delta" && p.convKey === "ep:2026-12-20-尼古喵喵-人定稿");
    expect(epDeltas.length).toBeGreaterThanOrEqual(2);
    expect(epDeltas.map((d) => d.kind === "push" ? d.seq : -1)).toEqual(epDeltas.map((_, i) => i + 1));

    proc.exit(0);
  });
});
