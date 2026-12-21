import { describe, expect, it } from "vitest";
import { PROTOCOL_VERSION, type ConvEntry, type Health, type Provenance } from "../../src/shared/protocol";
import { healthAlerts, readyInfo } from "../../src/renderer/sessionHeaderLogic";

const frame = (t: string, extra: Record<string, unknown> = {}): ConvEntry =>
  ({ k: "frame", at: 1, frame: { v: 1, t, seq: 1, sid: "s-1", ...extra } }) as unknown as ConvEntry;

const makeHealth = (overrides: {
  codeFreeze?: Health["codeFreeze"];
  buildProvenance?: Provenance;
} = {}): Health => ({
  protocolVersion: PROTOCOL_VERSION,
  isPackaged: false,
  repoRoot: "/tmp/repo",
  repoRootProblem: null,
  repoHead: "abcdef0123456789abcdef0123456789abcdef01",
  python: "/usr/bin/python3",
  losslessJson: true,
  capabilities: { approvals: true, approvalsDetail: "ok" },
  codeFreeze: overrides.codeFreeze ?? { ok: true, detail: "clean" },
  buildProvenance: overrides.buildProvenance ?? { kind: "dev" },
  reach: "ok",
  reachDetail: "ok",
  diagnostics: [],
});

describe("readyInfo", () => {
  it("returns default ReadyInfo for empty arrays and non-ready entries", () => {
    const empty = {
      scope: null,
      llm: null,
      degradeReason: null,
      otherSessions: 0,
      otherLatest: null,
    };
    expect(readyInfo([])).toEqual(empty);

    const nonReadyEntries: ConvEntry[] = [
      { k: "user", at: 1, text: "hello" },
      { k: "spawned", at: 2, mode: "new", pid: 42 },
      { k: "settled", at: 3, turnId: "t-1", timedOut: false },
      frame("notice", { level: "info", code: "n1", text: "msg" }),
      frame("model_config", { model: "claude", reasoning_effort: "low" }),
    ];
    expect(readyInfo(nonReadyEntries)).toEqual(empty);
  });

  it("maps scope to string, llm === 'ok' to 'ok', and other llm values to 'degraded'", () => {
    expect(
      readyInfo([
        frame("ready", {
          scope: "auto",
          llm: "ok",
          degrade_reason: null,
          other_sessions: [],
        }),
      ]),
    ).toEqual({
      scope: "auto",
      llm: "ok",
      degradeReason: null,
      otherSessions: 0,
      otherLatest: null,
    });

    expect(
      readyInfo([
        frame("ready", {
          scope: 42,
          llm: "degraded",
          degrade_reason: "quota exceeded",
        }),
      ]),
    ).toEqual({
      scope: "42",
      llm: "degraded",
      degradeReason: "quota exceeded",
      otherSessions: 0,
      otherLatest: null,
    });

    expect(
      readyInfo([
        frame("ready", {
          scope: "asset",
          llm: "offline",
          degrade_reason: 123,
        }),
      ]),
    ).toEqual({
      scope: "asset",
      llm: "degraded",
      degradeReason: null,
      otherSessions: 0,
      otherLatest: null,
    });

    expect(
      readyInfo([
        frame("ready", {
          scope: "auto",
          llm: undefined,
          degrade_reason: "",
        }),
      ]),
    ).toEqual({
      scope: "auto",
      llm: "degraded",
      degradeReason: "",
      otherSessions: 0,
      otherLatest: null,
    });
  });

  it("applies last-writer-wins across multiple ready frames and ignores interleaved entries", () => {
    const entries: ConvEntry[] = [
      { k: "spawned", at: 1, mode: "new", pid: 10 },
      frame("ready", {
        scope: "asset",
        llm: "degraded",
        degrade_reason: "missing key",
        other_sessions: [{ sid: "first-session-id" }],
      }),
      { k: "user", at: 2, text: "retry" },
      frame("notice", { level: "warn", code: "x", text: "y" }),
      frame("ready", {
        scope: "auto",
        llm: "ok",
        degrade_reason: null,
        other_sessions: [{ sid: "aaa11111bbbb" }, { sid: "1234567890abcdef" }],
      }),
      frame("model_config", { model: "gpt-5" }),
    ];

    expect(readyInfo(entries)).toEqual({
      scope: "auto",
      llm: "ok",
      degradeReason: null,
      otherSessions: 2,
      otherLatest: "12345678",
    });
  });

  it("resets otherSessions and otherLatest when a subsequent ready frame has empty other_sessions", () => {
    const entries: ConvEntry[] = [
      frame("ready", {
        scope: "asset",
        llm: "degraded",
        degrade_reason: "missing key",
        other_sessions: [{ sid: "prior-session-1234" }],
      }),
      frame("ready", {
        scope: "auto",
        llm: "ok",
        degrade_reason: null,
        other_sessions: [],
      }),
    ];

    expect(readyInfo(entries)).toEqual({
      scope: "auto",
      llm: "ok",
      degradeReason: null,
      otherSessions: 0,
      otherLatest: null,
    });
  });

  it("handles other_sessions arrays, 8-char sid slicing, missing/non-string sid, and non-array fallbacks", () => {
    // Slices last sid to 8 characters
    expect(
      readyInfo([
        frame("ready", {
          scope: "auto",
          llm: "ok",
          other_sessions: [{ sid: "ignored-0000" }, { sid: "abcdef1234567890" }],
        }),
      ]),
    ).toMatchObject({
      otherSessions: 2,
      otherLatest: "abcdef12",
    });

    // Keeps shorter sid intact
    expect(
      readyInfo([
        frame("ready", {
          scope: "auto",
          llm: "ok",
          other_sessions: [{ sid: "short" }],
        }),
      ]),
    ).toMatchObject({
      otherSessions: 1,
      otherLatest: "short",
    });

    // Keeps exact 8-character sid intact
    expect(
      readyInfo([frame("ready", { scope: "auto", llm: "ok", other_sessions: [{ sid: "12345678" }] })]),
    ).toMatchObject({ otherSessions: 1, otherLatest: "12345678" });

    // Preserves empty-string sid (typeof "" === "string", distinct from missing/non-string sid)
    expect(
      readyInfo([frame("ready", { scope: "auto", llm: "ok", other_sessions: [{ sid: "" }] })]),
    ).toMatchObject({ otherSessions: 1, otherLatest: "" });

    // Missing sid on last element preserves otherSessions count and returns null otherLatest
    expect(
      readyInfo([
        frame("ready", {
          scope: "auto",
          llm: "ok",
          other_sessions: [{ sid: "first12345" }, {}],
        }),
      ]),
    ).toMatchObject({
      otherSessions: 2,
      otherLatest: null,
    });

    // Non-string sid on last element preserves otherSessions count and returns null otherLatest
    expect(
      readyInfo([
        frame("ready", {
          scope: "auto",
          llm: "ok",
          other_sessions: [{ sid: 987654321 }],
        }),
      ]),
    ).toMatchObject({
      otherSessions: 1,
      otherLatest: null,
    });

    // Non-array other_sessions falls back safely
    for (const invalid of [null, undefined, "not-an-array", { sid: "abc" }, 5]) {
      expect(
        readyInfo([
          frame("ready", {
            scope: "auto",
            llm: "ok",
            other_sessions: invalid,
          }),
        ]),
      ).toMatchObject({
        otherSessions: 0,
        otherLatest: null,
      });
    }
  });
});

describe("healthAlerts", () => {
  it("returns an empty array for null health", () => {
    expect(healthAlerts(null)).toEqual([]);
  });

  it("returns no alerts when codeFreeze.ok is true or null and buildProvenance is dev or consistent", () => {
    const safeFreezes: Health["codeFreeze"][] = [
      { ok: true, detail: "protected" },
      { ok: null, detail: "unknown freeze state" },
    ];
    const safeProvenances: Provenance[] = [
      { kind: "dev" },
      { kind: "consistent", gitHead: "abcdef0123456789" },
    ];

    for (const codeFreeze of safeFreezes) {
      for (const buildProvenance of safeProvenances) {
        expect(healthAlerts(makeHealth({ codeFreeze, buildProvenance }))).toEqual([]);
      }
    }
  });

  it("emits the code-freeze alert when codeFreeze.ok === false", () => {
    const h = makeHealth({
      codeFreeze: { ok: false, detail: "pipeline/ is writable during production" },
      buildProvenance: { kind: "consistent", gitHead: "1234567890abcdef" },
    });
    expect(healthAlerts(h)).toEqual([
      "代码写保护提醒：pipeline/ is writable during production",
    ]);
  });

  it("emits exact banner strings for each warning Provenance variant", () => {
    expect(
      healthAlerts(makeHealth({ buildProvenance: { kind: "dirty", gitHead: "abcdef0123456789" } })),
    ).toEqual(["界面构建含未提交改动"]);

    expect(
      healthAlerts(
        makeHealth({
          buildProvenance: { kind: "stale", gitHead: "deadbeef1234567890abcdef" },
        }),
      ),
    ).toEqual(["界面未按当前源码重建（构建于 deadbeef）"]);

    expect(
      healthAlerts(
        makeHealth({ buildProvenance: { kind: "incomparable", gitHead: "abcdef0123456789" } }),
      ),
    ).toEqual(["无法比对界面构建版本（构建提交不在本仓库）"]);

    expect(
      healthAlerts(
        makeHealth({ buildProvenance: { kind: "unknown", message: "git not found" } }),
      ),
    ).toEqual(["无法比对界面构建版本：git not found"]);
  });

  it("returns code-freeze alert followed by provenance alert when both are active", () => {
    const h = makeHealth({
      codeFreeze: { ok: false, detail: "write guard disabled" },
      buildProvenance: { kind: "stale", gitHead: "1a2b3c4d5e6f7a8b9c0d" },
    });
    expect(healthAlerts(h)).toEqual([
      "代码写保护提醒：write guard disabled",
      "界面未按当前源码重建（构建于 1a2b3c4d）",
    ]);
  });
});
