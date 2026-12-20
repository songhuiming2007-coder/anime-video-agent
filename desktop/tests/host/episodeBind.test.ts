// ADR-0033：create_episode 批准改名放行、episode_bound 活会话原地重键、HostService 兜底与卡面校验单测。
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import type { OutFrame } from "../../src/shared/convFrames";
import type { Envelope, SnapshotStatus } from "../../src/shared/protocol";
import type { SessionProc } from "../../src/host/spawner";
import { isFeedbackAllowedForDecision, type EpisodeBoundEvent } from "../../src/host/episodeBind";
import { HostService } from "../../src/host/service";
import { SessionManager } from "../../src/host/sessions";
import { createEpisodeNameProblem } from "../../src/renderer/HumanCards";
import { cleanup, makeFixtureRepo, mkEpisode } from "../helpers";

class FakeProc implements SessionProc {
  pid = 5151;
  writes: string[] = [];
  private out: ((b: Buffer) => void)[] = [];
  private exitFns: ((c: number | null, s: string | null) => void)[] = [];
  private nextSeq = 1;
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
    const seq = this.nextSeq++;
    for (const fn of this.out) fn(Buffer.from(`${JSON.stringify({ v: 1, sid, seq, ...frame })}\n`));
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
      { epKey: "2026-12-20-尼古喵喵-人定稿", migrated: true, sid: "aaaabbbbccccdddd", messages: 4, wasFocused: true },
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

  it("重键后（生产 coalesceMs=50）立刻新开 idea 会话，旧进程退出绝不误伤新 idea 槽位", async () => {
    const pushes: Envelope[] = [];
    const procs: FakeProc[] = [];
    let changedCalls = 0;
    const mgr = new SessionManager({
      spawnSession: () => {
        const p = new FakeProc();
        const sid = procs.length === 0 ? "1111111111111111" : "2222222222222222";
        procs.push(p);
        queueMicrotask(() =>
          p.feed(
            {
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
            },
            sid,
          ),
        );
        return p;
      },
      resolveKey: async () => ({ name: "K", value: "V" }),
      resolveWebKeys: async () => ({}),
      now: () => 100,
      bootId: "boot2",
      push: (e) => pushes.push(e),
      diag: () => undefined,
      blocked: () => false,
      repoRoot: () => "/repo",
      isActive: () => false,
      canReadApprovals: () => false,
      listProxyModels: async () => ({ ok: false, text: "no" }),
      killGroup: () => undefined,
      groupAlive: () => false,
      changed: () => { changedCalls += 1; },
      onEpisodeBound: (evt) => `/repo/data/episodes/${evt.epKey}`,
      timing: { readyMs: 2000, coalesceMs: 50, settleMs: 60_000, sendAckMs: 1000, answerAckMs: 1000, endWaitMs: 50, killGraceMs: 50 },
    });

    const p1Send = mgr.send("idea", { key: "idea", epKey: null, abs: null, mode: "idea" }, "第一段");
    await new Promise((r) => setTimeout(r, 15));
    const proc1 = procs[0];
    const req1 = JSON.parse(proc1.writes[0]);
    proc1.feed({ t: "turn_started", turn_id: "t1", rid: req1.rid }, "1111111111111111");
    await p1Send;

    const changedBefore = changedCalls;
    proc1.feed(
      { t: "episode_bound", episode: "2026-12-20-重键隔离", session_kind: "episode", scope: "creative", migrated: true, messages: 2 },
      "1111111111111111",
    );
    // 有 onEpisodeBound 时不再重复触发 changed()
    expect(changedCalls).toBe(changedBefore);

    // 紧接着新开一段 idea 会话
    const p2Send = mgr.send("idea", { key: "idea", epKey: null, abs: null, mode: "idea", fresh: true }, "第二段");
    await new Promise((r) => setTimeout(r, 15));
    const proc2 = procs[1];
    const req2 = JSON.parse(proc2.writes[0]);
    proc2.feed({ t: "turn_started", turn_id: "t2", rid: req2.rid }, "2222222222222222");
    await p2Send;
    proc2.feed(
      {
        t: "turn_finished", turn_id: "t2", stopped: "done",
        llm_calls: 1, tool_calls: 0, tool_executions: 0, duplicates_rejected: 0, checkpoints: 0,
        wrapup: "none", duration_s: 0.1, prompt_chars: 10, prompt_tokens: null, lookups: null,
        compacted: false, tokens_before: null, tokens_after: null, context_window: null,
      },
      "2222222222222222",
    );

    // 旧进程退出只影响已重键的 ep 槽位，绝不影响新开的 idea 槽位
    proc1.exit(0);
    await new Promise((r) => setTimeout(r, 70));
    expect(mgr.snapshot("ep:2026-12-20-重键隔离").phase).toBe("exited");
    expect(mgr.snapshot("idea").phase).toBe("idle");
    expect(mgr.snapshot("idea").sid).toBe("2222222222222222");

    // 对已 blur 的后台 idea 会话收到 episode_bound，onEpisodeBound 必须收到 wasFocused: false
    const bgBound: EpisodeBoundEvent[] = [];
    const origOnBound = (mgr as unknown as { deps: { onEpisodeBound?: (e: EpisodeBoundEvent) => string | null } }).deps.onEpisodeBound;
    (mgr as unknown as { deps: { onEpisodeBound?: (e: EpisodeBoundEvent) => string | null } }).deps.onEpisodeBound = (evt) => {
      bgBound.push(evt);
      return origOnBound?.(evt) ?? null;
    };
    mgr.blur("idea");
    proc2.feed(
      { t: "episode_bound", episode: "2026-12-20-后台转正", session_kind: "episode", scope: "creative", migrated: true, messages: 1 },
      "2222222222222222",
    );
    expect(bgBound).toEqual([
      { epKey: "2026-12-20-后台转正", migrated: true, sid: "2222222222222222", messages: 1, wasFocused: false },
    ]);
    proc2.exit(0);
  });

  it("createEpisodeNameProblem 拦截非法期名并放行合法期名", () => {
    expect(createEpisodeNameProblem("2026-12-20-尼古喵喵-作死合集")).toBeNull();
    expect(createEpisodeNameProblem("")).not.toBeNull();
    expect(createEpisodeNameProblem("   ")).not.toBeNull();
    expect(createEpisodeNameProblem(".")).not.toBeNull();
    expect(createEpisodeNameProblem("..")).not.toBeNull();
    expect(createEpisodeNameProblem(".hidden")).not.toBeNull();
    expect(createEpisodeNameProblem("_idea")).not.toBeNull();
    expect(createEpisodeNameProblem("-flag")).not.toBeNull();
    expect(createEpisodeNameProblem("2026-12-20-a/b")).not.toBeNull();
    expect(createEpisodeNameProblem("2026-12-20-a\\b")).not.toBeNull();
    expect(createEpisodeNameProblem("2026-12-20-句尾。")).not.toBeNull();
    expect(createEpisodeNameProblem("2026-12-20-dot.")).not.toBeNull();
    expect(createEpisodeNameProblem("a".repeat(256))).not.toBeNull();
  });

  it("HostService.handleEpisodeBound：单发 summary + 推 episode.bound + 刷新进度 + refreshEpisodes 落空时回算 abs", async () => {
    const repo = makeFixtureRepo();
    try {
      const statusCalls: string[] = [];
      const pushes: Envelope[] = [];
      const svc = new HostService(
        { userData: join(repo, "ud"), isPackaged: false, appPath: join(repo, "desktop"), devRepoRoot: repo },
        {
          timers: false,
          fetchStatus: async (_repo, ep): Promise<SnapshotStatus> => {
            statusCalls.push(ep);
            return {
              ok: true,
              value: {
                episode_dir: ep, episode_name: ep.split("/").pop()!, current_step: "01 选题",
                is_blocked: false, block_reason: null, completed_steps: [], next_action: "",
                next_command: null, docs_ref: "", advisories: [],
              },
            };
          },
        },
      );
      svc.attach((e) => pushes.push(e));
      await svc.start();

      // 场景 1：磁盘已建好新期 → 刷列表、推单次 episodes.summary + episode.bound、并异步触发 refreshEpisodeStatuses
      const epAbs = mkEpisode(repo, "2026-12-20-bound-ok");
      pushes.length = 0;
      statusCalls.length = 0;
      const gotAbs = (svc as unknown as { handleEpisodeBound(e: EpisodeBoundEvent): string | null }).handleEpisodeBound({
        epKey: "2026-12-20-bound-ok", migrated: true, sid: "1111222233334444", messages: 3,
      });
      expect(gotAbs).toBe(epAbs);
      // 同步阶段恰好推一次 episodes.summary 与一次 episode.bound（不重复双发）
      expect(pushes.filter((p) => p.kind === "push" && p.topic === "episodes.summary").length).toBe(1);
      expect(pushes.filter((p) => p.kind === "push" && p.topic === "episode.bound").length).toBe(1);
      await new Promise((r) => setTimeout(r, 30));
      // 异步进度刷新完成后拉到真实工序，侧栏不再停留在 "…"
      expect(statusCalls.some((p) => p.endsWith("2026-12-20-bound-ok"))).toBe(true);

      // 场景 2：refreshEpisodes 未扫到（例如瞬间断连 / 目录尚未可见）→ 绝不返回 null，必须回算 dataRoot/episodes/<epKey>
      const fallbackAbs = (svc as unknown as { handleEpisodeBound(e: EpisodeBoundEvent): string | null }).handleEpisodeBound({
        epKey: "2026-12-20-transient-miss", migrated: true, sid: "1111222233334444", messages: 1, wasFocused: true,
      });
      expect(fallbackAbs).toBe(join(repo, "data", "episodes", "2026-12-20-transient-miss"));

      // 场景 3（P1-R2-3）：用户先点「＋ 新会话」（ideaFresh=true 且旧会话已 blur），后台旧会话发来 episode_bound（wasFocused=false）
      // 绝不清除 ideaFresh，且对外推送的 episode.bound 帧剥离内部字段 wasFocused
      const svcAny = svc as unknown as { ideaFresh: boolean; handleEpisodeBound(e: EpisodeBoundEvent): string | null };
      svcAny.ideaFresh = true;
      pushes.length = 0;
      svcAny.handleEpisodeBound({
        epKey: "2026-12-20-bound-ok", migrated: true, sid: "1111222233334444", messages: 2, wasFocused: false,
      });
      expect(svcAny.ideaFresh).toBe(true);
      const boundPush = pushes.find((p) => p.kind === "push" && p.topic === "episode.bound");
      expect(boundPush && boundPush.kind === "push" && "wasFocused" in (boundPush.data as Record<string, unknown>)).toBe(false);
    } finally {
      cleanup(repo);
    }
  });
});
