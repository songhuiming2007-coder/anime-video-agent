// 助手回复局部引用：纯文本结构化信封的拼装、解析与预览（零 DOM / Node 依赖，TG-3）。
//
// 为什么采用纯文本结构化信封而非新增 wire 字段：
// 1. 实时回合、排队插话（queued / steer_delivered / steer_returned）、历史回放、会话压缩（compact.py）
//    与上下文老化（aging.py）天然共用同一条纯文本用户消息通路，完全兼容旧历史记录；
// 2. 引文每行强制加 `> `（空行写作 `>`），即便被引用的助手原文自身含 `>`、`[回复]` 或 `[引用助手原文]`
//    也绝不与外层信封冲突，实现 100% 无损往返解析。

export interface QuoteDraft {
  id: string;
  text: string;
}

export interface ParsedQuotedMessage {
  quotes: string[];
  body: string;
}

/** 单条消息最多挂载的引用段数：防连续误点把输入框顶满，同时覆盖多段对照追问场景 */
export const MAX_QUOTES_PER_MESSAGE = 10;

const SINGLE_HEADER = "[引用助手原文]";
const REPLY_HEADER = "[回复]";

/** 规范化选区文本：统一换行、去首尾空白、将 3+ 连续空行压为双换行（保留段落结构）。 */
export function normalizeQuoteText(raw: string): string {
  return raw
    .replace(/\r\n?/g, "\n")
    .trim()
    .replace(/\n{3,}/g, "\n\n");
}

/** 折叠为单行紧凑预览（用于输入框引用卡片与排队提示）。 */
export function quotePreview(text: string, maxChars = 72): string {
  const oneLine = text.replace(/\s+/g, " ").trim();
  if (oneLine.length <= maxChars) return oneLine;
  return `${oneLine.slice(0, Math.max(1, maxChars - 1))}…`;
}

function encodeQuoteBlock(header: string, normalized: string): string {
  const lines = normalized.split("\n").map((line) => (line === "" ? ">" : `> ${line}`));
  return `${header}\n${lines.join("\n")}`;
}

/** 将零或多段助手引文与用户回复拼成无歧义消息文本。无有效引文时原样返回 body。 */
export function formatQuotedMessage(quotes: readonly { text: string }[], body: string): string {
  const cleaned: string[] = [];
  for (const q of quotes) {
    const t = normalizeQuoteText(q.text);
    if (t !== "") cleaned.push(t);
  }
  if (cleaned.length === 0) return body;

  const blocks = cleaned.map((text, idx) =>
    encodeQuoteBlock(cleaned.length === 1 ? SINGLE_HEADER : `[引用助手原文 ${idx + 1}]`, text),
  );
  const reply = body.replace(/\r\n?/g, "\n").replace(/^\n+|\n+$/g, "");
  if (reply === "") return blocks.join("\n\n");
  return `${blocks.join("\n\n")}\n\n${REPLY_HEADER}\n${reply}`;
}

function isEnvelopeStart(lines: readonly string[], idx: number): boolean {
  if (idx + 1 >= lines.length) return false;
  const h = lines[idx];
  if (h !== SINGLE_HEADER && h !== "[引用助手原文 1]") return false;
  const next = lines[idx + 1];
  return next === ">" || next.startsWith("> ");
}

/** 从指定行号起解析单个严格引用信封（头部 + 引文块 + 可选 `[回复]` 及后续正文直至下个合法信封或文末）。 */
function parseEnvelopeFrom(
  lines: readonly string[],
  start: number,
): { quotes: string[]; bodies: string[] } | null {
  if (start + 1 >= lines.length) return null;
  const first = lines[start];
  let multiMode = false;
  if (first === SINGLE_HEADER) {
    multiMode = false;
  } else if (first === "[引用助手原文 1]") {
    multiMode = true;
  } else {
    return null;
  }

  const quotes: string[] = [];
  let i = start;

  while (i < lines.length) {
    const expectedHeader = multiMode ? `[引用助手原文 ${quotes.length + 1}]` : SINGLE_HEADER;
    if (lines[i] !== expectedHeader) return null;
    i += 1;

    const qLines: string[] = [];
    while (i < lines.length) {
      const line = lines[i];
      if (line === ">") {
        qLines.push("");
        i += 1;
      } else if (line.startsWith("> ")) {
        qLines.push(line.slice(2));
        i += 1;
      } else {
        break;
      }
    }
    if (qLines.length === 0) return null;
    quotes.push(qLines.join("\n"));

    const finishSelf = (bodies: string[]) =>
      multiMode && quotes.length < 2 ? null : { quotes, bodies };

    if (i === lines.length) {
      return finishSelf([]);
    }
    // 紧接另一个被 `\n` 拼接的纯引文信封（如退回/合并的仅引文消息）
    if (isEnvelopeStart(lines, i)) {
      if (multiMode && quotes.length < 2) return null;
      const rest = parseEnvelopeFrom(lines, i);
      if (rest !== null) {
        return { quotes: [...quotes, ...rest.quotes], bodies: rest.bodies };
      }
      return null;
    }
    // 区块之间必须恰有一行空行分隔
    if (lines[i] !== "" || i + 1 >= lines.length) {
      return null;
    }
    i += 1;

    const nextHeader = lines[i];
    if (nextHeader === REPLY_HEADER) {
      if (multiMode && quotes.length < 2) return null;
      const bodyStart = i + 1;
      // 扫描回复正文：仅当遇到独立信封头且其后整段构成合法信封序列时，才识别为拼接的下一条引用消息
      for (let j = bodyStart; j < lines.length; j += 1) {
        if (!isEnvelopeStart(lines, j)) continue;
        const rest = parseEnvelopeFrom(lines, j);
        if (rest !== null) {
          let bodyEnd = j;
          // 剥掉拼接两条信封时插入的单行空分隔符（`\n\n`）
          if (bodyEnd > bodyStart && lines[bodyEnd - 1] === "") bodyEnd -= 1;
          const ownBody = lines.slice(bodyStart, bodyEnd).join("\n");
          const bodies = ownBody === "" ? rest.bodies : [ownBody, ...rest.bodies];
          return { quotes: [...quotes, ...rest.quotes], bodies };
        }
      }
      const body = bodyStart < lines.length ? lines.slice(bodyStart).join("\n") : "";
      return { quotes, bodies: body === "" ? [] : [body] };
    }
    if (multiMode && nextHeader === `[引用助手原文 ${quotes.length + 1}]`) {
      continue;
    }
    // 空行后紧接另一条独立信封（如 `[q1无回复, q2].join("\n\n")`）
    if (isEnvelopeStart(lines, i)) {
      if (multiMode && quotes.length < 2) return null;
      const rest = parseEnvelopeFrom(lines, i);
      if (rest !== null) {
        return { quotes: [...quotes, ...rest.quotes], bodies: rest.bodies };
      }
    }
    return null;
  }

  return null;
}

/**
 * 解析由 `formatQuotedMessage` 生成的消息（并兼容多条拼接的严格信封）。
 * 对所有不符合严格信封格式的历史/普通消息，原样返回 `{ quotes: [], body: raw }`，绝不误伤用户手写文本。
 */
export function parseQuotedMessage(raw: string): ParsedQuotedMessage {
  const norm = raw.replace(/\r\n?/g, "\n");
  const lines = norm.split("\n");
  const parsed = parseEnvelopeFrom(lines, 0);
  if (parsed === null) return { quotes: [], body: raw };
  return { quotes: parsed.quotes, body: parsed.bodies.join("\n") };
}

/** 将多条消息（如排队退回/退出退回）无损合并为单条规范文本；若任意一条含引用信封，统一合成标准单一信封。 */
export function mergeQuotedMessages(messages: readonly string[]): string {
  const nonEmpty = messages.filter((m) => m !== "");
  if (nonEmpty.length === 0) return "";
  if (nonEmpty.length === 1) return nonEmpty[0];
  const parsedList = nonEmpty.map((m) => parseQuotedMessage(m));
  if (!parsedList.some((p) => p.quotes.length > 0)) {
    return nonEmpty.join("\n");
  }
  const allQuotes: { text: string }[] = [];
  const allBodies: string[] = [];
  for (const p of parsedList) {
    for (const q of p.quotes) allQuotes.push({ text: q });
    const cleaned = p.body.replace(/\r\n?/g, "\n").replace(/^\n+|\n+$/g, "");
    if (cleaned !== "") allBodies.push(cleaned);
  }
  return formatQuotedMessage(allQuotes, allBodies.join("\n"));
}

/** 脱敏用户消息中的 `/login <凭据>` 参数（含纯文本与带引用信封的回复体），防止密钥进时间线。 */
export function redactLoginSecret(raw: string): string {
  if (/^\/login\s+\S/i.test(raw.trim())) {
    return "/login [凭据参数已脱敏]";
  }
  const parsed = parseQuotedMessage(raw);
  if (parsed.quotes.length > 0 && /^\/login\s+\S/i.test(parsed.body.trim())) {
    return formatQuotedMessage(
      parsed.quotes.map((text) => ({ text })),
      "/login [凭据参数已脱敏]",
    );
  }
  return raw;
}

/** 排队中消息的紧凑预览：避免原始引用信封的多行 `>` 铺满排队条。 */
export function queuedTextPreview(raw: string): string {
  const parsed = parseQuotedMessage(raw);
  if (parsed.quotes.length === 0) return raw;
  const tag = `[引用 ${parsed.quotes.length} 段]`;
  const summary = parsed.body.trim() !== "" ? quotePreview(parsed.body, 96) : quotePreview(parsed.quotes[0], 64);
  return `${tag} ${summary}`;
}

/** 发送失败或退回时把引文无损插回当前草稿列表前部，按 id 去重（绝不静默丢弃用户引文）。 */
export function restoreQuoteDrafts(
  existing: readonly QuoteDraft[],
  sent: readonly QuoteDraft[],
): QuoteDraft[] {
  const seen = new Set<string>();
  const out: QuoteDraft[] = [];
  for (const item of [...sent, ...existing]) {
    if (seen.has(item.id)) continue;
    seen.add(item.id);
    out.push(item);
  }
  return out;
}
