import { describe, expect, it } from "vitest";
import { emptyConvStore, reduceConvs } from "../../src/renderer/convStore";
import type { OutFrame } from "../../src/shared/convFrames";
import type { ConvSnapshot } from "../../src/shared/protocol";

const card = (id: string): OutFrame => ({ v: 1, t: "request", seq: 1, sid: null, request_id: id });

const snap = (open: OutFrame[]): ConvSnapshot => ({
  convKey: "ep:A",
  generation: "boot:1",
  seq: 3,
  phase: "running",
  turnId: "t1",
  entries: [],
  truncatedHead: false,
  open,
  framesLost: 0,
  settlePending: null,
  keyProblem: null,
});

describe("待答区跟随 delta 的 open（D36）", () => {
  it("delta 里 open 收缩 → 本地 open 立即少一张卡（整体替换，不做本地合并）", () => {
    let store = reduceConvs(emptyConvStore, { type: "snapshot", snap: snap([card("q6")]) }).store;
    const r = reduceConvs(store, {
      type: "delta",
      delta: { convKey: "ep:A", generation: "boot:1", seq: 4, entries: [], phase: "running", turnId: "t1", open: [card("q7")], keyProblem: null },
    });
    expect(r.resnapshot).toBeNull();
    store = r.store;
    expect(store.convs["ep:A"].open.map((o) => o.request_id)).toEqual(["q7"]);
  });
});

describe("D173 thinking_delta 归并与 thinking 原地替换", () => {
  it("连续 thinking_delta 合并为一条，定型 thinking 帧即使在 assistant_delta 之后到达也原地替换", () => {
    let store = reduceConvs(emptyConvStore, { type: "snapshot", snap: snap([]) }).store;
    const d1 = reduceConvs(store, {
      type: "delta",
      delta: {
        convKey: "ep:A",
        generation: "boot:1",
        seq: 4,
        entries: [
          { k: "frame", at: 1, frame: { v: 1, t: "thinking_delta", seq: 1, sid: "s1", turn_id: "t1", text: "第一句" } },
          { k: "frame", at: 2, frame: { v: 1, t: "thinking_delta", seq: 2, sid: "s1", turn_id: "t1", text: "第二句" } },
        ],
        phase: "running",
        turnId: "t1",
        open: [],
        keyProblem: null,
      },
    });
    store = d1.store;
    expect(store.convs["ep:A"].entries).toHaveLength(1);
    expect(store.convs["ep:A"].entries[0]).toMatchObject({ k: "frame", frame: { t: "thinking_delta", text: "第一句第二句" } });

    const d2 = reduceConvs(store, {
      type: "delta",
      delta: {
        convKey: "ep:A",
        generation: "boot:1",
        seq: 5,
        entries: [
          { k: "frame", at: 3, frame: { v: 1, t: "assistant_delta", seq: 3, sid: "s1", turn_id: "t1", text: "正文" } },
          { k: "frame", at: 4, frame: { v: 1, t: "thinking", seq: 4, sid: "s1", turn_id: "t1", text: "第一句第二句（完整）" } },
        ],
        phase: "running",
        turnId: "t1",
        open: [],
        keyProblem: null,
      },
    });
    store = d2.store;
    expect(store.convs["ep:A"].entries.map((e) => (e.k === "frame" ? e.frame.t : e.k))).toEqual(["thinking", "assistant_delta"]);
    expect(store.convs["ep:A"].entries[0]).toMatchObject({ k: "frame", frame: { t: "thinking", text: "第一句第二句（完整）" } });
  });

  it("P1-3：流式重试不跨过 llm_retry 覆写坏思考，思考中插话 queued 不打断原地替换", () => {
    let store = reduceConvs(emptyConvStore, { type: "snapshot", snap: snap([]) }).store;
    // 1) 第 1 次思考断流触发 llm_retry → 第 2 次思考定型必须落在 notice(llm_retry) 之后
    store = reduceConvs(store, {
      type: "delta",
      delta: {
        convKey: "ep:A",
        generation: "boot:1",
        seq: 4,
        entries: [
          { k: "frame", at: 1, frame: { v: 1, t: "thinking_delta", seq: 1, sid: "s1", turn_id: "t1", text: "坏思考" } },
          { k: "frame", at: 2, frame: { v: 1, t: "notice", seq: 2, sid: "s1", level: "warn", code: "llm_retry", text: "重试" } },
          { k: "frame", at: 3, frame: { v: 1, t: "thinking_delta", seq: 3, sid: "s1", turn_id: "t1", text: "好思考" } },
          { k: "frame", at: 4, frame: { v: 1, t: "thinking", seq: 4, sid: "s1", turn_id: "t1", text: "好思考（完整）" } },
        ],
        phase: "running",
        turnId: "t1",
        open: [],
        keyProblem: null,
      },
    }).store;
    const types = store.convs["ep:A"].entries.map((e) => (e.k === "frame" ? e.frame.t : e.k));
    expect(types).toEqual(["thinking_delta", "notice", "thinking"]);
    expect(store.convs["ep:A"].entries[2]).toMatchObject({ k: "frame", frame: { t: "thinking", text: "好思考（完整）" } });

    // 2) 思考期间用户排队插话（queued），前后两段 thinking_delta 均被定型 thinking 清理替换
    let store2 = reduceConvs(emptyConvStore, { type: "snapshot", snap: snap([]) }).store;
    store2 = reduceConvs(store2, {
      type: "delta",
      delta: {
        convKey: "ep:A",
        generation: "boot:1",
        seq: 4,
        entries: [
          { k: "frame", at: 1, frame: { v: 1, t: "thinking_delta", seq: 1, sid: "s1", turn_id: "t2", text: "前半" } },
          { k: "frame", at: 2, frame: { v: 1, t: "queued", seq: 2, sid: "s1", id: "q1", text: "插话" } },
          { k: "frame", at: 3, frame: { v: 1, t: "thinking_delta", seq: 3, sid: "s1", turn_id: "t2", text: "后半" } },
          { k: "frame", at: 4, frame: { v: 1, t: "thinking", seq: 4, sid: "s1", turn_id: "t2", text: "完整思考" } },
        ],
        phase: "running",
        turnId: "t2",
        open: [],
        keyProblem: null,
      },
    }).store;
    expect(store2.convs["ep:A"].entries.map((e) => (e.k === "frame" ? e.frame.t : e.k))).toEqual(["thinking", "queued"]);
    expect(store2.convs["ep:A"].entries[0]).toMatchObject({ k: "frame", frame: { t: "thinking", text: "完整思考" } });
  });

  it("activity 瞬态槽经 snapshot / delta 同步更新与清零（entries 为空照常更新）", () => {
    const initial = {
      ...snap([]),
      activity: {
        turnId: "t1",
        phase: "requesting" as const,
        step: 1,
        sinceMs: 1000,
        payloadBytes: 4096,
        estTokens: 1200,
        model: "gemini-4-neon",
        effort: "high",
        timeoutS: 300,
      },
    };
    let store = reduceConvs(emptyConvStore, { type: "snapshot", snap: initial }).store;
    expect(store.convs["ep:A"].activity?.phase).toBe("requesting");

    store = reduceConvs(store, {
      type: "delta",
      delta: {
        convKey: "ep:A",
        generation: "boot:1",
        seq: 4,
        entries: [],
        phase: "running",
        turnId: "t1",
        open: [],
        keyProblem: null,
        activity: {
          turnId: "t1",
          phase: "retrying",
          step: 1,
          sinceMs: 2000,
          attempt: 1,
          maxAttempts: 2,
          delayS: 4,
          reason: "首包超时",
          action: "aged_retry",
        },
      },
    }).store;
    expect(store.convs["ep:A"].activity).toMatchObject({ phase: "retrying", action: "aged_retry", delayS: 4 });

    store = reduceConvs(store, {
      type: "delta",
      delta: {
        convKey: "ep:A",
        generation: "boot:1",
        seq: 5,
        entries: [],
        phase: "idle",
        turnId: null,
        open: [],
        keyProblem: null,
        activity: null,
      },
    }).store;
    expect(store.convs["ep:A"].activity).toBeNull();
  });
});
