// 助手回复局部引用的拼装、无损解析、排队预览与失败恢复单测。
import { describe, expect, it } from "vitest";
import {
  containsLoginSecret,
  formatQuotedMessage,
  hasWrappedOrAnnotatedLogin,
  MAX_QUOTES_PER_MESSAGE,
  mergeQuotedMessages,
  normalizeQuoteText,
  parseQuotedMessage,
  queuedTextPreview,
  quotePreview,
  redactLoginSecret,
  restoreQuoteDrafts,
} from "../../src/shared/quoteFormat";

describe("quoteFormat", () => {
  it("normalizeQuoteText 统一换行、去首尾空白并压缩 3+ 连续空行", () => {
    expect(normalizeQuoteText("  \r\n第一行\r\n\r\n\r\n\r\n第二行\r第三行 \n  ")).toBe(
      "第一行\n\n第二行\n第三行",
    );
    expect(normalizeQuoteText("   \n\t  ")).toBe("");
  });

  it("quotePreview 折叠空白并在超长时以省略号截断", () => {
    expect(quotePreview("第一行\n   第二行\t第三行", 72)).toBe("第一行 第二行 第三行");
    expect(quotePreview("abcdefghij", 6)).toBe("abcde…");
    expect(quotePreview("abcdef", 6)).toBe("abcdef");
  });

  it("无有效引用时 formatQuotedMessage 原样返回 body", () => {
    expect(formatQuotedMessage([], "普通回复")).toBe("普通回复");
    expect(formatQuotedMessage([{ text: "  \n  " }], "普通回复")).toBe("普通回复");
  });

  it("单段引用的组织格式清晰无歧义且可无损还原", () => {
    const formatted = formatQuotedMessage(
      [{ text: "建议第 3 集 05:12 切入这里。" }],
      "第 3 集这里其实是回忆画面，换第 5 集。",
    );
    expect(formatted).toBe(
      "[引用助手原文]\n> 建议第 3 集 05:12 切入这里。\n\n[回复]\n第 3 集这里其实是回忆画面，换第 5 集。",
    );
    expect(parseQuotedMessage(formatted)).toEqual({
      quotes: ["建议第 3 集 05:12 切入这里。"],
      body: "第 3 集这里其实是回忆画面，换第 5 集。",
    });
  });

  it("多段引用带顺序编号，即使原文含空行、嵌套引用符、代码块与伪造信封头也能无损往返", () => {
    const q1 = "第一段\n\n> 嵌套引用\n[回复]\n[引用助手原文 2]";
    const q2 = "```python\ndef f():\n    return 1\n```";
    const body = "这两段前后矛盾\n请以第二段为准";
    const formatted = formatQuotedMessage([{ text: q1 }, { text: q2 }], body);
    expect(formatted).toContain("[引用助手原文 1]");
    expect(formatted).toContain("[引用助手原文 2]");
    expect(formatted).toContain("> > 嵌套引用");
    expect(formatted).toContain("> [回复]");
    expect(parseQuotedMessage(formatted)).toEqual({
      quotes: [q1, q2],
      body,
    });
  });

  it("仅引文无正文也能合法往返解析", () => {
    const formatted = formatQuotedMessage([{ text: "这一句有问题" }], "");
    expect(formatted).toBe("[引用助手原文]\n> 这一句有问题");
    expect(parseQuotedMessage(formatted)).toEqual({
      quotes: ["这一句有问题"],
      body: "",
    });
  });

  it("旧历史消息与非标准格式原样退回纯正文，不误拆用户手写内容", () => {
    const legacyCases = [
      "普通用户消息",
      "> 这是用户手写的 markdown 引用\n正文",
      "前面有字\n[引用助手原文]\n> 片段\n\n[回复]\n内容",
      "[引用助手原文]\n缺少尖括号前缀\n\n[回复]\n内容",
      "[引用助手原文 1]\n> 第一段\n\n[引用助手原文 3]\n> 跳号\n\n[回复]\n内容",
      "[引用助手原文]\n> 第一段\n[回复]\n缺少空行分隔",
      "[引用助手原文]\n> 第一段\n\n[未知段落]\n内容",
      "[引用助手原文 1]\n> 第一段\n\n[引用助手原文]\n> 混用单段头",
      "[引用助手原文 1]\n> 仅一段多段头",
      "[引用助手原文 1]\n> 仅一段多段头\n\n[回复]\n正文",
    ];
    for (const raw of legacyCases) {
      expect(parseQuotedMessage(raw), raw).toEqual({ quotes: [], body: raw });
    }
  });

  it("回复正文包含伪造信封头时仍保持 100% 无损往返，不误拆正文", () => {
    const body = "请检查这段模板：\n[引用助手原文]\n> 示例";
    const formatted = formatQuotedMessage([{ text: "原话 A" }], body);
    expect(parseQuotedMessage(formatted)).toEqual({
      quotes: ["原话 A"],
      body,
    });
  });

  it("queuedTextPreview 对引用消息给出紧凑摘要，普通消息不变", () => {
    expect(queuedTextPreview("直接改一下第 2 段")).toBe("直接改一下第 2 段");
    const msg = formatQuotedMessage([{ text: "原话 A" }, { text: "原话 B" }], "请把这两处都改掉");
    expect(queuedTextPreview(msg)).toBe("[引用 2 段] 请把这两处都改掉");
  });

  it("mergeQuotedMessages 无损合并多条排队消息并忽略纯空白项（与 Python 侧口径一致）", () => {
    const q1 = formatQuotedMessage([{ text: "原话 A" }], "回复 1");
    const q2 = formatQuotedMessage([{ text: "原话 B" }], "回复 2");
    const mergedBoth = mergeQuotedMessages([q1, q2]);
    expect(mergedBoth).toContain("[引用助手原文 1]");
    expect(mergedBoth).toContain("[引用助手原文 2]");
    expect(mergedBoth).not.toContain("[引用助手原文]\n");
    expect(parseQuotedMessage(mergedBoth)).toEqual({
      quotes: ["原话 A", "原话 B"],
      body: "回复 1\n回复 2",
    });
    // 纯空白项必须被忽略，不注入空白正文行
    expect(mergeQuotedMessages(["   ", "\t\n", q2])).toBe(q2);
    // [普通消息, 引用2] 与 [仅引文, 补充] 经 mergeQuotedMessages 合并后均可无损拆回
    const mix1 = mergeQuotedMessages(["先看普通消息", q2]);
    expect(parseQuotedMessage(mix1)).toEqual({
      quotes: ["原话 B"],
      body: "先看普通消息\n回复 2",
    });
    const qOnly = formatQuotedMessage([{ text: "仅引文" }], "");
    const mix2 = mergeQuotedMessages([qOnly, "补充说明"]);
    expect(parseQuotedMessage(mix2)).toEqual({
      quotes: ["仅引文"],
      body: "补充说明",
    });
  });

  it("containsLoginSecret / hasWrappedOrAnnotatedLogin / redactLoginSecret 严防密钥透传", () => {
    expect(containsLoginSecret("/login sk-secret-123")).toBe(true);
    expect(hasWrappedOrAnnotatedLogin("/login sk-secret-123", false)).toBe(false);
    expect(hasWrappedOrAnnotatedLogin("/login sk-secret-123", true)).toBe(true);
    const wrapped = formatQuotedMessage([{ text: "助手原话" }], "/login sk-secret-456");
    expect(containsLoginSecret(wrapped)).toBe(true);
    expect(hasWrappedOrAnnotatedLogin(wrapped, false)).toBe(true);
    expect(redactLoginSecret("/login sk-secret-123")).toBe("/login [凭据参数已脱敏]");
    const redacted = redactLoginSecret(wrapped);
    expect(redacted).not.toContain("sk-secret-456");
    expect(parseQuotedMessage(redacted)).toEqual({
      quotes: ["助手原话"],
      body: "/login [凭据参数已脱敏]",
    });
    expect(containsLoginSecret("普通提问 /login 只是提到命令")).toBe(false);
    expect(redactLoginSecret("普通提问 /login 只是提到命令")).toBe("普通提问 /login 只是提到命令");
  });

  it("restoreQuoteDrafts 将失败消息的引用插回队首、按 id 去重且不静默丢弃", () => {
    const sent = [
      { id: "q-1", text: "旧引用 1" },
      { id: "q-2", text: "旧引用 2" },
    ];
    const existing = [
      { id: "q-2", text: "重复 id" },
      { id: "q-3", text: "新引用 3" },
    ];
    expect(restoreQuoteDrafts(existing, sent)).toEqual([
      { id: "q-1", text: "旧引用 1" },
      { id: "q-2", text: "旧引用 2" },
      { id: "q-3", text: "新引用 3" },
    ]);

    const many = Array.from({ length: MAX_QUOTES_PER_MESSAGE + 5 }, (_, i) => ({
      id: `id-${i}`,
      text: `片段 ${i}`,
    }));
    expect(restoreQuoteDrafts([], many)).toHaveLength(MAX_QUOTES_PER_MESSAGE + 5);
  });
});
