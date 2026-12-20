// ADR-0033：选题会话经 create_episode 审批卡原地转正后的宿主侧辅助逻辑（零循环，独立子模块）。
import type { OutFrame } from "../shared/convFrames";
import type { ConvKey, CreatedEpisode } from "../shared/protocol";

export type EpisodeBoundEvent = CreatedEpisode & { wasFocused?: boolean };

export interface RebindableSession {
  stateKey: string;
  key: ConvKey;
  abs: string | null;
  generation: string;
  sid: string | null;
  seq: number;
  buffered: unknown[];
  activityDirty: boolean;
  flushTimer: NodeJS.Timeout | null;
}

/** 校验答复是否允许携带 feedback：普通工具仅拒绝可附说明；create_episode 允许批准时传人微调后的期名。 */
export function isFeedbackAllowedForDecision(req: OutFrame, decision: string): boolean {
  if (req.kind !== "tool_call" || req.feedback_allowed !== true) return false;
  if (decision === "reject") return true;
  if (decision === "approve") {
    const fields = req.fields && typeof req.fields === "object" ? (req.fields as Record<string, unknown>) : null;
    return fields?.tool === "create_episode";
  }
  return false;
}

export function parseEpisodeBoundFrame(f: OutFrame): { epKey: string; migrated: boolean; messages: number } | null {
  const epKey = typeof f.episode === "string" ? f.episode.trim() : "";
  if (!epKey) return null;
  const migrated = f.migrated === true;
  const messages = typeof f.messages === "number" && Number.isSafeInteger(f.messages) ? f.messages : 0;
  return { epKey, migrated, messages };
}

/**
 * 将正在运行的选题 SessionState 原地重键到新期 `ep:<epKey>`：
 * - 取消待发防抖定时器、清空未刷 delta（由调用方随后为旧键与新键各推一份权威 conv.snapshot）；
 * - 更新 states / focused 索引与新 generation，确保后续同一回合的 conv.delta 无缝落在 `ep:<epKey>`。
 */
export function rebindStateToEpisode<S extends RebindableSession>(
  states: Map<string, S>,
  focused: Map<ConvKey, string>,
  s: S,
  epKey: string,
  nextGeneration: string,
  nextStateKey: string,
): { oldKey: ConvKey; newKey: ConvKey; wasFocused: boolean } {
  const oldKey = s.key;
  const oldStateKey = s.stateKey;
  const newKey: ConvKey = `ep:${epKey}`;
  if (s.flushTimer) {
    clearTimeout(s.flushTimer);
    s.flushTimer = null;
  }
  s.buffered = [];
  s.activityDirty = false;
  states.delete(oldStateKey);
  const wasFocused = focused.get(oldKey) === oldStateKey;
  if (wasFocused) focused.delete(oldKey);
  s.key = newKey;
  s.stateKey = nextStateKey;
  s.generation = nextGeneration;
  s.seq = 0;
  states.set(nextStateKey, s);
  focused.set(newKey, nextStateKey);
  return { oldKey, newKey, wasFocused };
}
