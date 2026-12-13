// 会话头纯逻辑模块（纯 .ts，零 JSX、零 RPC 写调用）：ready/model 状态归约、推理档位启发式与模型源分组。
// 受 TG-4′/TG-10 保护的 conv.command / conv.end / conv.resume / app.setDefaults 全部保留在 SessionHeader.tsx。
import type { AuthStatusResult, ConvEntry, ConvPhase, Health, ModelSourceInfo } from "../shared/protocol";

export interface ReadyInfo {
  scope: string | null;
  llm: "ok" | "degraded" | null;
  degradeReason: string | null;
  otherSessions: number;
  otherLatest: string | null;
}

export function readyInfo(entries: readonly ConvEntry[]): ReadyInfo {
  let out: ReadyInfo = { scope: null, llm: null, degradeReason: null, otherSessions: 0, otherLatest: null };
  for (const e of entries) {
    if (e.k !== "frame" || e.frame.t !== "ready") continue;
    const f = e.frame;
    const others = Array.isArray(f.other_sessions) ? (f.other_sessions as { sid?: string }[]) : [];
    const last = others.length > 0 ? others[others.length - 1].sid : null;
    out = {
      scope: String(f.scope),
      llm: f.llm === "ok" ? "ok" : "degraded",
      degradeReason: typeof f.degrade_reason === "string" ? f.degrade_reason : null,
      otherSessions: others.length,
      otherLatest: typeof last === "string" ? last.slice(0, 8) : null,
    };
  }
  return out;
}

export function healthAlerts(health: Health | null): string[] {
  if (!health) return [];
  const alerts: string[] = [];
  if (health.codeFreeze.ok === false) alerts.push(`代码写保护提醒：${health.codeFreeze.detail}`);
  const p = health.buildProvenance;
  if (p.kind === "dirty") alerts.push("界面构建含未提交改动");
  else if (p.kind === "stale") alerts.push(`界面未按当前源码重建（构建于 ${p.gitHead.slice(0, 8)}）`);
  else if (p.kind === "incomparable") alerts.push("无法比对界面构建版本（构建提交不在本仓库）");
  else if (p.kind === "unknown") alerts.push(`无法比对界面构建版本：${p.message}`);
  return alerts;
}

// ---------------- D91：本会话模型与推理强度 ----------------

export interface ModelInfo {
  model: string | null;
  effort: string | null;
  modelSource: "session" | "default";
  effortSource: "session" | "default";
}

/** 最近一帧 model_config（ready 也带同样字段，取后到的）；会话没起过为 null */
export function modelInfo(entries: readonly ConvEntry[]): ModelInfo | null {
  let out: ModelInfo | null = null;
  for (const e of entries) {
    if (e.k !== "frame" || (e.frame.t !== "model_config" && e.frame.t !== "ready")) continue;
    const f = e.frame;
    if (!("model" in f)) continue;
    out = {
      model: typeof f.model === "string" ? f.model : null,
      effort: typeof f.reasoning_effort === "string" ? f.reasoning_effort : null,
      modelSource: f.model_source === "session" ? "session" : "default",
      effortSource: f.effort_source === "session" ? "session" : "default",
    };
  }
  return out;
}

/** 档位 → 中文词（与 pipeline/agent/model_switch.py 的 EFFORT_LABELS 同表） */
export const EFFORT_LABELS: Readonly<Record<string, string>> = {
  none: "关", minimal: "极低", low: "低", medium: "中", high: "高", xhigh: "超高", auto: "自动", max: "最大",
};

export function effortText(effort: string | null): string {
  return effort === null ? "默认" : EFFORT_LABELS[effort] ?? effort;
}

/** D156/D168：每档的描述（照 Pi 档位语义与 token 预算）。 */
export const EFFORT_DESCRIPTIONS: Readonly<Record<string, string>> = {
  none: "不启用推理",
  minimal: "极简推理（~1k token）",
  low: "轻度推理（~2k token）",
  medium: "中等推理（~8k token）",
  high: "深度推理（~16k token）",
  xhigh: "超高推理（~32k token）",
  max: "最大推理（~64k token）",
  auto: "由模型自行决定",
};

const EFFORT_ORDER: readonly string[] = ["none", "minimal", "low", "medium", "high", "xhigh", "auto", "max"];
const EFFORT_DEFAULT_LIST: readonly string[] = ["none", "minimal", "low", "medium", "high", "xhigh", "auto"];

/** D168：按模型家族推断客户端兜底推理档位（与服务端 _family_heuristic_efforts 同源，永不锁死）。 */
export function clientFamilyEfforts(model: string | null): string[] {
  if (!model) return [...EFFORT_DEFAULT_LIST];
  const low = model.trim().toLowerCase();
  const bare = low.includes("/") ? low.slice(low.lastIndexOf("/") + 1) : low;
  if (["claude-opus-4-6", "claude-opus-4.6", "claude-opus-5", "claude-sonnet-4-6", "claude-sonnet-4.6", "claude-sonnet-5"].some((p) => bare.includes(p))) {
    return ["none", "minimal", "low", "medium", "high", "xhigh", "max"];
  }
  if (bare.startsWith("claude-") || bare.startsWith("gpt-5") || bare.startsWith("gpt-6") || bare.startsWith("o1") || bare.startsWith("o3") || bare.startsWith("o4") || bare.includes("codex")) {
    return ["none", "minimal", "low", "medium", "high", "xhigh"];
  }
  if (bare.startsWith("gemini-2.5") || bare.startsWith("gemini-3")) {
    return ["none", "minimal", "low", "medium", "high"];
  }
  if (bare.startsWith("deepseek")) {
    return ["none", "low", "medium", "high"];
  }
  return [...EFFORT_DEFAULT_LIST];
}

/** D168：三层前端支持集解析：model_efforts[model] > 服务端 directEfforts > 模型家族启发式兜底。 */
export function resolveSupportedEfforts(
  model: string | null,
  modelEfforts: Readonly<Record<string, readonly string[]>> | null | undefined,
  directEfforts: readonly string[] | null | undefined,
): string[] {
  if (model && modelEfforts) {
    if (model in modelEfforts) return [...modelEfforts[model]];
    const firstSlash = model.indexOf("/");
    const rest = firstSlash >= 0 ? model.slice(firstSlash + 1) : model;
    if (rest in modelEfforts) return [...modelEfforts[rest]];
    const lastSlash = model.lastIndexOf("/");
    const bare = lastSlash >= 0 ? model.slice(lastSlash + 1) : model;
    if (bare in modelEfforts) return [...modelEfforts[bare]];
  }
  if (directEfforts && directEfforts.length > 0) {
    return [...directEfforts];
  }
  if (directEfforts && directEfforts.length === 0 && model) {
    return [];
  }
  return clientFamilyEfforts(model);
}

/** D168：推理档位映射为 0..5 信号格数（按钮可视化指示）。 */
export function effortBarLevel(effort: string | null): number {
  switch (effort) {
    case "minimal":
      return 1;
    case "low":
      return 2;
    case "medium":
    case "auto":
      return 3;
    case "high":
      return 4;
    case "xhigh":
    case "max":
      return 5;
    default:
      return 0;
  }
}

/** D156：Shift+Tab 循环档位的纯函数——从 efforts 支持集里挑出当前档的下一档。 */
export function nextEffort(efforts: readonly string[] | null, current: string | null): string | null {
  if (!efforts || efforts.length === 0) return null;
  const order = EFFORT_ORDER.filter((lv) => efforts.includes(lv));
  if (order.length === 0) return null;
  const idx = current === null ? -1 : order.indexOf(current);
  return order[(idx + 1) % order.length];
}

export type ModelOpenReq = { which: "model" | "effort" | "login"; n: number };

export function modelCtlUsable(phase: ConvPhase): boolean {
  return phase === "none" || phase === "idle" || phase === "running";
}

export function modelCtlHint(phase: ConvPhase): string | undefined {
  if (phase === "running") return "当前正在跑，切换在下个回合生效";
  if (phase === "none") return "会话未启动：选择后存下，发第一条消息时生效";
  return undefined;
}

export function modelPopNote(phase: ConvPhase): string | null {
  if (phase === "running") return "切换在本回合结束后、下个回合生效";
  if (phase === "none") return "会话未启动：选择存下，发第一条消息时生效";
  return null;
}

const CHANNEL_LABELS: Readonly<Record<string, string>> = {
  devin: "Devin",
  antigravity: "Antigravity",
  opencode: "OpenCode",
  deepseek: "DeepSeek",
  openai: "OpenAI",
  anthropic: "Anthropic",
  google: "Google",
  cognition: "Cognition",
  moonshot: "Moonshot",
  nvidia: "NVIDIA",
};

function formatChannelLabel(raw: string): string {
  const trimmed = raw.trim();
  const mapped = CHANNEL_LABELS[trimmed.toLowerCase()];
  if (mapped) return mapped;
  if (/^[a-z]+$/.test(trimmed) && trimmed.length <= 24) {
    return trimmed[0].toUpperCase() + trimmed.slice(1);
  }
  return trimmed;
}

export function sourceKindLabel(kind: string): string {
  switch (kind) {
    case "oauth":
    case "oauth_pkce":
    case "oauth_device":
      return "OAuth";
    case "api_key":
      return "API Key";
    case "env":
      return "环境变量";
    case "proxy":
      return "代理";
    case "config":
      return "配置";
    default:
      return kind;
  }
}

export function shortSourceLabel(meta: ModelSourceInfo): string {
  if (meta.source_id.startsWith("default:") && meta.channel) {
    return `${meta.channel} · 代理`;
  }
  if (meta.source_id === "cliproxyapi") {
    return meta.channel ? `CLIProxy · ${meta.channel}` : "CLIProxyAPI";
  }
  if (meta.source_id === "ollama") return "Ollama";
  if (meta.source_id === "lmstudio") return "LM Studio";
  if (meta.source_id === "default") return meta.source_name.startsWith("默认代理") ? "默认代理" : "默认配置";
  return meta.source_name;
}

interface ResolvedModelSource {
  id: string;
  label: string;
  shortLabel: string;
  kindLabel: string;
  displayModel: string;
  channel?: string;
  ownedBy?: string;
  endpoint?: string;
}

interface ModelEntryItem {
  id: string;
  displayModel: string;
  sourceBadge: string;
  ownedBy?: string;
  endpoint?: string;
  searchText: string;
}

interface ModelSourceGroup {
  id: string;
  label: string;
  shortLabel: string;
  kindLabel: string;
  endpoint?: string;
  items: ModelEntryItem[];
}

function matchesActiveModelSource(active: ModelSourceInfo, trimmed: string): boolean {
  if (active.source_id === "default" || active.source_id.startsWith("default:")) {
    return active.wire_model === trimmed;
  }
  return Boolean(active.wire_model && `${active.source_id}/${active.wire_model}` === trimmed);
}

export function resolveModelSource(
  model: string | null,
  modelSources: Readonly<Record<string, ModelSourceInfo>> | null | undefined,
  authStatus: AuthStatusResult | null | undefined,
  activeModelSource?: ModelSourceInfo | null,
): ResolvedModelSource | null {
  if (!model || model.trim() === "") return null;
  const trimmed = model.trim();
  const direct =
    modelSources?.[trimmed] ??
    (activeModelSource && matchesActiveModelSource(activeModelSource, trimmed)
      ? activeModelSource
      : undefined);
  if (direct) {
    const shortLabel = shortSourceLabel(direct);
    return {
      id: direct.source_id,
      label: direct.source_name,
      shortLabel,
      kindLabel: sourceKindLabel(direct.source_kind),
      displayModel: direct.display_model || trimmed,
      ...(direct.channel ? { channel: direct.channel } : {}),
      ...(direct.owned_by ? { ownedBy: direct.owned_by } : {}),
      ...(direct.endpoint ? { endpoint: direct.endpoint } : {}),
    };
  }
  const slash = trimmed.indexOf("/");
  if (slash > 0) {
    const pid = trimmed.slice(0, slash);
    const rest = trimmed.slice(slash + 1).trim();
    const providers = authStatus?.providers ?? [];
    const matched = providers.find((p) => p.connected && (p.id === pid || (p.aliases ?? []).includes(pid)));
    if (matched && rest !== "" && matched.models.includes(rest)) {
      const meta: ModelSourceInfo = {
        source_id: matched.id,
        source_name: matched.name,
        source_kind: matched.auth_type || "api_key",
        wire_model: rest,
        display_model: rest,
      };
      return {
        id: matched.id,
        label: matched.name,
        shortLabel: shortSourceLabel(meta),
        kindLabel: sourceKindLabel(meta.source_kind),
        displayModel: rest,
      };
    }
    const ch = formatChannelLabel(pid);
    return {
      id: `default:${pid.toLowerCase()}`,
      label: `${ch} (默认代理)`,
      shortLabel: `${ch} · 代理`,
      kindLabel: "代理",
      displayModel: rest || trimmed,
      channel: ch,
    };
  }
  return {
    id: "default",
    label: "默认配置",
    shortLabel: "默认配置",
    kindLabel: "配置",
    displayModel: trimmed,
  };
}

export function groupModelsBySource(
  models: readonly string[] | null,
  modelSources: Readonly<Record<string, ModelSourceInfo>> | null | undefined,
  authStatus: AuthStatusResult | null | undefined,
  query: string,
  sourceFilter: string | null,
): { allGroups: ModelSourceGroup[]; filteredGroups: ModelSourceGroup[] } {
  if (!models || models.length === 0) return { allGroups: [], filteredGroups: [] };
  const byGroup = new Map<string, ModelSourceGroup>();
  for (const m of models) {
    const src = resolveModelSource(m, modelSources, authStatus) ?? {
      id: "default",
      label: "默认配置",
      shortLabel: "默认配置",
      kindLabel: "配置",
      displayModel: m,
    };
    let grp = byGroup.get(src.id);
    if (!grp) {
      grp = {
        id: src.id,
        label: src.label,
        shortLabel: src.shortLabel,
        kindLabel: src.kindLabel,
        ...(src.endpoint ? { endpoint: src.endpoint } : {}),
        items: [],
      };
      byGroup.set(src.id, grp);
    }
    const searchText = [
      m,
      src.displayModel,
      src.label,
      src.shortLabel,
      src.id,
      src.kindLabel,
      src.channel ?? "",
      src.ownedBy ?? "",
      src.endpoint ?? "",
    ]
      .join(" ")
      .toLowerCase();
    grp.items.push({
      id: m,
      displayModel: src.displayModel,
      sourceBadge: src.shortLabel,
      ...(src.ownedBy ? { ownedBy: src.ownedBy } : {}),
      ...(src.endpoint ? { endpoint: src.endpoint } : {}),
      searchText,
    });
  }
  const providerOrder = new Map<string, number>();
  (authStatus?.providers ?? []).forEach((p, idx) => providerOrder.set(p.id, idx));
  const rankOf = (g: ModelSourceGroup): [number, number, string] => {
    const pIdx = providerOrder.get(g.id);
    if (pIdx !== undefined) return [0, pIdx, g.label];
    if (g.id.startsWith("default:")) return [1, 0, g.label];
    if (g.id === "default") return [2, 0, g.label];
    return [3, 0, g.label];
  };
  const allGroups = [...byGroup.values()].sort((a, b) => {
    const ra = rankOf(a);
    const rb = rankOf(b);
    return ra[0] - rb[0] || ra[1] - rb[1] || ra[2].localeCompare(rb[2]);
  });
  const tokens = query
    .trim()
    .toLowerCase()
    .split(/\s+/)
    .filter(Boolean);
  const effectiveFilter =
    sourceFilter && allGroups.some((grp) => grp.id === sourceFilter) ? sourceFilter : null;
  const filteredGroups: ModelSourceGroup[] = [];
  for (const grp of allGroups) {
    if (effectiveFilter && grp.id !== effectiveFilter) continue;
    const items =
      tokens.length === 0
        ? grp.items
        : grp.items.filter((item) => tokens.every((tok) => item.searchText.includes(tok)));
    if (items.length > 0) {
      filteredGroups.push({ ...grp, items });
    }
  }
  return { allGroups, filteredGroups };
}
