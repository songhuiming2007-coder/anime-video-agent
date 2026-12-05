// 本地假 LLM 端点（Spec 10 PR4：真实 core + 本地假端点）。OpenAI 兼容的 POST /v1/chat/completions。
//
// 与 Spec 9 的 Python 假端点（tests/test_agent_protocol.py::FakeEndpoint）同一纪律：
// 请求里 tool_calls 与随后 tool 消息的配对不齐 → 回 400（服务商对缺配对历史的已知行为，A2）。
// 这样「配对是否齐全」由真实 core 发出的请求体本身证明，而不是由测试另写一份期望。
//
// 只监听 127.0.0.1（TF-2：夹具断言 base_url 以 http://127.0.0.1: 开头）。零 fs 写入。
import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";

export type WireMessage = { role: string; content?: unknown; reasoning_content?: string; tool_calls?: { id: string; function: { name: string; arguments: string } }[]; tool_call_id?: string };
export type ChatRequest = { model: string; messages: WireMessage[]; tools?: unknown[]; tool_choice?: string; reasoning_effort?: string; stream?: boolean };
/** 一次回复：助手消息本体；`delayMs` 让这一次响应延迟；`stream: true` 时以 SSE 分片发送；`status` 非 200 时模拟服务端错误（用于测重试倒计时）。 */
export type Reply = { message: WireMessage; delayMs?: number; usage?: Record<string, unknown>; stream?: boolean; status?: number; errorMessage?: string };

export interface FakeLlm {
  url: string;
  requests: ChatRequest[];
  badPairings: number;
  /** 追加剧本：第 n 次请求取第 n 条；用完后重复最后一条。 */
  push(...replies: Reply[]): void;
  /** D80：core 后台起名的请求另记、另回，不占剧本序号、不进 requests（各用例按「第 n 次主循环请求」写剧本） */
  titleRequests: ChatRequest[];
  /** 起名请求的回复正文；null = 回 500（起名失败 → 侧栏保留首条消息兜底名）。默认 null：既有用例按首条消息认会话行，
   *  不受起名影响；测起名的用例显式设值 */
  titleReply: string | null;
  /** 起名请求的回复延迟（毫秒）：真实模型起名要几秒，标题晚于回合结束到达——测「收到标题帧才重取侧栏」要用它排除碰巧赶上 */
  titleDelayMs: number;
  close(): Promise<void>;
}

export function assistant(content: string): Reply {
  return { message: { role: "assistant", content } };
}

/**
 * 不出网自检（TF-2 的延伸）：剧本里任何形如 URL 的字符串都必须指向 127.0.0.1。
 * 真实 core 会**真的执行**被批准的工具（web_fetch、acquire fetch 调 yt-dlp……），
 * 这里比会话类夹具的 assertLocalUrls 更宽：不限工具名，扫全部参数。
 */
function assertLocalOnly(value: unknown, where: string): void {
  if (typeof value === "string") {
    if (/^[a-z][a-z0-9+.-]*:\/\//i.test(value) && !value.startsWith("http://127.0.0.1:")) throw new Error(`假 LLM 剧本里有非本机 URL（${where}）：${value}`);
    return;
  }
  if (Array.isArray(value)) return value.forEach((v) => assertLocalOnly(v, where));
  if (value && typeof value === "object") for (const v of Object.values(value)) assertLocalOnly(v, where);
}

let callSeq = 0;
/** 构造一条带 tool_calls 的回复。id 全局递增，免得同一会话里两次调用撞号（判重看的是参数，不是 id）。 */
export function toolCalls(...calls: { name: string; args: Record<string, unknown> }[]): Reply {
  for (const c of calls) assertLocalOnly(c.args, c.name);
  return {
    message: {
      role: "assistant",
      content: null,
      tool_calls: calls.map((c) => ({ id: `call_${++callSeq}`, type: "function", function: { name: c.name, arguments: JSON.stringify(c.args) } })) as WireMessage["tool_calls"],
    },
  };
}

export function pairingOk(messages: WireMessage[]): boolean {
  let i = 0;
  while (i < messages.length) {
    const calls = messages[i].tool_calls ?? [];
    if (calls.length) {
      const ids = calls.map((c) => String(c.id));
      const following: string[] = [];
      let j = i + 1;
      while (j < messages.length && messages[j].role === "tool") following.push(String(messages[j].tool_call_id)), j++;
      if (following.join("\u0000") !== ids.join("\u0000")) return false;
      i = j;
      continue;
    }
    i++;
  }
  return true;
}

/** D80：起名请求 = 首条系统消息是 core `session_titles.PROMPT`（以这句开头；改提示词时两处一起改） */
const TITLE_PROMPT_HEAD = "给下面这段对话起一个会话标题";
const isTitleRequest = (b: ChatRequest): boolean => {
  const first = b.messages?.[0];
  return first?.role === "system" && typeof first.content === "string" && first.content.startsWith(TITLE_PROMPT_HEAD);
};

export const FAKE_MODELS = ["fake", "gemini-3.8-flash-high", "kimi-k3", "kimi-k2.8"];

export async function startFakeLlm(): Promise<FakeLlm> {
  const replies: Reply[] = [];
  const state = { requests: [] as ChatRequest[], badPairings: 0, titleRequests: [] as ChatRequest[], titleReply: null as string | null, titleDelayMs: 0 };
  const sockets = new Set<import("node:net").Socket>();
  const server: Server = createServer((req, res) => {
    // D91：GET /v1/models（/model 命令与输入框模型按钮取列表）；夹具默认模型是 fake
    if (req.method === "GET") {
      const ok = (req.url ?? "").replace(/\/+$/, "").endsWith("/models");
      const data = Buffer.from(JSON.stringify(ok ? { object: "list", data: FAKE_MODELS.map((id) => ({ id })) } : { error: "not found" }), "utf-8");
      res.writeHead(ok ? 200 : 404, { "Content-Type": "application/json", "Content-Length": data.length });
      res.end(data);
      return;
    }
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer) => chunks.push(c));
    req.on("end", () => {
      const body = JSON.parse(Buffer.concat(chunks).toString("utf-8")) as ChatRequest;
      const answer = (status: number, payload: unknown): void => {
        const data = Buffer.from(JSON.stringify(payload), "utf-8");
        res.writeHead(status, { "Content-Type": "application/json", "Content-Length": data.length });
        res.end(data);
      };
      if (isTitleRequest(body)) {
        state.titleRequests.push(body);
        const reply = state.titleReply;
        const go = (): void => (reply === null ? answer(500, { error: { message: "title boom" } }) : answer(200, { choices: [{ message: { role: "assistant", content: reply } }] }));
        if (state.titleDelayMs > 0) setTimeout(go, state.titleDelayMs);
        else go();
        return;
      }
      state.requests.push(body);
      const index = state.requests.length - 1;
      if (!pairingOk(body.messages ?? [])) {
        state.badPairings++;
        answer(400, { error: { message: "tool messages not paired" } });
        return;
      }
      const reply = replies.length ? replies[Math.min(index, replies.length - 1)] : assistant("好");
      const sendSse = (): void => {
        res.writeHead(200, { "Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache" });
        const emit = (chunk: unknown): void => {
          res.write(`data: ${JSON.stringify(chunk)}\n\n`);
        };
        const msg = reply.message;
        emit({ choices: [{ index: 0, delta: { role: msg.role || "assistant" }, finish_reason: null }] });
        if (typeof msg.reasoning_content === "string" && msg.reasoning_content.length > 0) {
          const mid = Math.max(1, Math.floor(msg.reasoning_content.length / 2));
          emit({ choices: [{ index: 0, delta: { reasoning_content: msg.reasoning_content.slice(0, mid) }, finish_reason: null }] });
          if (mid < msg.reasoning_content.length) {
            emit({ choices: [{ index: 0, delta: { reasoning_content: msg.reasoning_content.slice(mid) }, finish_reason: null }] });
          }
        }
        if (typeof msg.content === "string" && msg.content.length > 0) {
          const mid = Math.max(1, Math.floor(msg.content.length / 2));
          emit({ choices: [{ index: 0, delta: { content: msg.content.slice(0, mid) }, finish_reason: null }] });
          if (mid < msg.content.length) {
            emit({ choices: [{ index: 0, delta: { content: msg.content.slice(mid) }, finish_reason: null }] });
          }
        }
        if (Array.isArray(msg.tool_calls) && msg.tool_calls.length > 0) {
          emit({
            choices: [{
              index: 0,
              delta: {
                tool_calls: msg.tool_calls.map((c, idx) => ({
                  index: idx,
                  id: c.id,
                  type: "function",
                  function: { name: c.function.name, arguments: c.function.arguments },
                })),
              },
              finish_reason: null,
            }],
          });
        }
        emit({
          choices: [{ index: 0, delta: {}, finish_reason: Array.isArray(msg.tool_calls) && msg.tool_calls.length > 0 ? "tool_calls" : "stop" }],
          ...(reply.usage ? { usage: reply.usage } : {}),
        });
        res.write("data: [DONE]\n\n");
        res.end();
      };
      const send = (): void => {
        if (reply.status !== undefined && reply.status !== 200) {
          answer(reply.status, { error: { message: reply.errorMessage ?? `HTTP ${String(reply.status)}` } });
          return;
        }
        if (reply.stream && body.stream) sendSse();
        else answer(200, { choices: [{ message: reply.message }], ...(reply.usage ? { usage: reply.usage } : {}) });
      };
      if (reply.delayMs) setTimeout(send, reply.delayMs);
      else send();
    });
  });
  server.on("connection", (s) => {
    sockets.add(s);
    s.on("close", () => sockets.delete(s));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const port = (server.address() as AddressInfo).port;
  return {
    url: `http://127.0.0.1:${port}/v1`,
    get requests() {
      return state.requests;
    },
    get badPairings() {
      return state.badPairings;
    },
    get titleRequests() {
      return state.titleRequests;
    },
    get titleReply() {
      return state.titleReply;
    },
    set titleReply(v: string | null) {
      state.titleReply = v;
    },
    get titleDelayMs() {
      return state.titleDelayMs;
    },
    set titleDelayMs(v: number) {
      state.titleDelayMs = v;
    },
    push: (...r: Reply[]) => void replies.push(...r),
    close: () =>
      new Promise<void>((resolve) => {
        for (const s of sockets) s.destroy();
        server.close(() => resolve());
      }),
  };
}
