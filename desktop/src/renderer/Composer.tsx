// Spec 10 §2.3 / §4.3：输入框与发送 / 停止。全仓唯一出现 "conv.send"、"conv.interrupt" 的文件。
//
// 「显式点击」纪律（§2.4 第 1 层，TG-10）：这两个方法的调用点只在原生元素（<textarea>/<button>/<div>）的事件处理器里，
// 处理器首句检查第一个形参的 nativeEvent.isTrusted、体内无循环与迭代方法、每个处理器至多一处此类调用。
// Enter 发送、Shift+Enter 换行、输入法选词中的 Enter 不发送（isComposing 或 keyCode 229，A2）；⌘. 中断当前回合。
// D79（照 Pi 的 steering）：回合在跑时也能发——消息先排队，这批工具跑完后送达模型；
// 排队中的消息显示在输入框上方，回合非正常结束（停止 / 出错）时退回输入框。
import { useEffect, useRef, useState, type ReactNode } from "react";
import type { QueuedMsg } from "../shared/convFold";
import type { MediaRoot } from "../shared/mediaUrl";
import type { ConvKey } from "../shared/protocol";
import {
  containsLoginSecret,
  formatQuotedMessage,
  parseQuotedMessage,
  queuedTextPreview,
  quotePreview,
  type QuoteDraft,
} from "../shared/quoteFormat";
import {
  countUniqueImages,
  draftsFromAnnotations,
  MAX_REGION_COMMENTS_PER_MESSAGE,
  regionCommentPreview,
  shortImageName,
  stripDraftAnnotations,
  type DraftRegionComment,
  type ImageAnnotation,
} from "../shared/regionComments";
import { FloatingTooltip } from "./floating";
import { Icon } from "./icons";
import { Disclosure, IconSwap } from "./motion";
import { errText, type RpcClient } from "./rpc";

/** 按会话保存未发送草稿，切去其他期或选题再切回时不丢字 */
const drafts = new Map<ConvKey, string>();
/** 按会话记录已回填过的退回消息键，切回时不再重复回填 */
const seenReturns = new Map<ConvKey, string>();
/** 模块级同步仓库代次：在 clearComposerState() 时同步递增，不依赖 React render 周期，堵死切仓微任务窗口的跨仓回灌 */
let repoEpoch = 0;

/** 切换仓库时同步递增代次并清空跨仓库草稿与退回游标，避免旧仓库在途拒收回灌污染新仓库同名会话（如 idea） */
export function clearComposerState(): void {
  repoEpoch += 1;
  drafts.clear();
  seenReturns.clear();
}

/** 读取当前同步仓库代次（供测试验证切仓微任务守卫） */
export function currentRepoEpoch(): number {
  return repoEpoch;
}

export function Composer({
  rpc,
  convKey,
  repoGen = 0,
  running,
  turnId,
  disabled,
  placeholder,
  queued = [],
  returned = null,
  prefillReq = null,
  quotes = [],
  onRemoveQuote,
  onClearQuotes,
  onRestoreQuotes,
  regionComments = [],
  onRemoveRegionComment,
  onClearRegionComments,
  onRestoreRegionComments,
  onJumpToImage,
  focusNonce = 0,
  toolbar = null,
  onSlash,
}: {
  rpc: RpcClient;
  convKey: ConvKey;
  /** 仓库切换代次：切仓后递增，拦截在途失败回调跨仓回灌旧草稿/引文/批注 */
  repoGen?: number;
  running: boolean;
  turnId: string | null;
  disabled: boolean;
  placeholder: string;
  queued?: QueuedMsg[];
  returned?: { key: string; text: string; annotations?: ImageAnnotation[] } | null;
  /** 外部请求预填输入框（例如上下文弹层里的「压缩上下文（/compact）」） */
  prefillReq?: { text: string; n: number } | null;
  /** 从助手回复选区挂载的待引用片段 */
  quotes?: readonly QuoteDraft[];
  onRemoveQuote?: (id: string) => void;
  onClearQuotes?: (targetKey: ConvKey) => void;
  onRestoreQuotes?: (targetKey: ConvKey, items: readonly QuoteDraft[]) => void;
  /** 从右侧图片预览框选累积的待发送区域批注 */
  regionComments?: readonly DraftRegionComment[];
  onRemoveRegionComment?: (id: string) => void;
  onClearRegionComments?: (targetKey: ConvKey) => void;
  onRestoreRegionComments?: (targetKey: ConvKey, items: readonly DraftRegionComment[]) => void;
  onJumpToImage?: (root: MediaRoot, rel: string) => void;
  /** 递增时自动聚焦输入框（例如点击「引用」按钮后） */
  focusNonce?: number;
  /** D91：输入框下一行的左侧控件（模型 / 推理强度按钮，照 ZCode 工具栏）；由 App 传入 */
  toolbar?: ReactNode;
  /** D91/D170：裸 `/model`、`/thinking`、`/login` 先交给它（展开工具栏下拉/登录弹窗）；返回 true = 已接手、不发送。 */
  onSlash?: (cmd: "/model" | "/thinking" | "/login") => boolean;
}) {
  const [value, setValue] = useState(() => drafts.get(convKey) ?? "");
  const [error, setError] = useState<string | null>(null);
  const [errNonce, setErrNonce] = useState(0);
  const [inFlight, setInFlight] = useState(0);
  const [stopping, setStopping] = useState(false);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  const convKeyRef = useRef(convKey);
  const annotsOverCap = regionComments.length > MAX_REGION_COMMENTS_PER_MESSAGE;
  const canSend = !disabled && !annotsOverCap && (value.trim() !== "" || regionComments.length > 0);
  const target = convKey === "idea" ? "选题会话" : convKey.startsWith("proj:") ? `企划会话 · ${convKey.slice(5)}` : convKey.slice(3);

  const showError = (msg: string) => {
    setError(msg);
    setErrNonce((n) => n + 1);
  };

  // 切换会话或切换仓库时加载该会话草稿并清理瞬时错误 / 停止态
  useEffect(() => {
    convKeyRef.current = convKey;
    setValue(drafts.get(convKey) ?? "");
    setError(null);
    setInFlight(0);
    setStopping(false);
    // 首次访问某会话时记下此刻已有的退回键（无退回记 ""），避免切走后后台新产生的退回在切回时被误吞
    if (!seenReturns.has(convKey)) {
      seenReturns.set(convKey, returned ? returned.key : "");
    }
  }, [convKey, repoGen]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!running) setStopping(false);
  }, [running]);

  // 退回只回填一次：挂载或切会话时已存在的退回不再回填；含引用信封或图片批注时拆回对应草稿区
  useEffect(() => {
    if (!returned) return;
    if (seenReturns.get(convKey) === returned.key) return;
    seenReturns.set(convKey, returned.key);
    if (returned.annotations && returned.annotations.length > 0 && onRestoreRegionComments) {
      onRestoreRegionComments(convKey, draftsFromAnnotations(returned.annotations, `ret:${returned.key}`));
    }
    const parsed = parseQuotedMessage(returned.text);
    if (parsed.quotes.length > 0 && onRestoreQuotes) {
      onRestoreQuotes(
        convKey,
        parsed.quotes.map((text, idx) => ({ id: `ret:${returned.key}:${idx}`, text })),
      );
    }
    const bodyText = parsed.quotes.length > 0 ? parsed.body : returned.text;
    if (bodyText !== "") {
      setValue((v) => {
        const next = v.trim() === "" ? bodyText : `${v}\n${bodyText}`;
        drafts.set(convKey, next);
        return next;
      });
    }
  }, [convKey, onRestoreQuotes, onRestoreRegionComments, returned]);

  // 外部预填（例如 /compact）：写入输入框并聚焦
  useEffect(() => {
    if (!prefillReq) return;
    setValue(prefillReq.text);
    drafts.set(convKeyRef.current, prefillReq.text);
    setError(null);
    requestAnimationFrame(() => {
      const el = inputRef.current;
      if (!el) return;
      el.focus();
      el.setSelectionRange(prefillReq.text.length, prefillReq.text.length);
    });
  }, [prefillReq?.n]); // eslint-disable-line react-hooks/exhaustive-deps

  // 外部聚焦请求（例如选中助手文字点「引用」后直接续写回复）
  useEffect(() => {
    if (focusNonce <= 0) return;
    requestAnimationFrame(() => {
      const el = inputRef.current;
      if (!el || el.disabled) return;
      el.focus();
      const end = el.value.length;
      el.setSelectionRange(end, end);
    });
  }, [focusNonce]);

  const updateValue = (next: string) => {
    setValue(next);
    if (next === "") drafts.delete(convKey);
    else drafts.set(convKey, next);
    if (error !== null) setError(null);
  };

  return (
    <div
      className="composer"
      onKeyDown={(e) => {
        if (!e.nativeEvent.isTrusted) return;
        if (!running || stopping) return;
        if (!(e.metaKey || e.ctrlKey) || e.key !== ".") return;
        e.preventDefault();
        const targetKey = convKey;
        setStopping(true);
        setError(null);
        void rpc.call("conv.interrupt", { convKey: targetKey, turnId: turnId ?? "" }).catch((err) => {
          if (convKeyRef.current !== targetKey) return;
          setStopping(false);
          showError(errText(err));
        });
      }}
    >
      <Disclosure key={`queue:${convKey}`} open={queued.length > 0} keepLastContent>
        {queued.length > 0 && (
          <div className="composer-queue" data-testid="composer-queue">
            {queued.map((q) => (
              <div key={q.id} className="composer-queued ui-card-enter" data-testid="composer-queued" title="排队中：这批工具跑完后送达">
                <span className="muted">排队中</span>
                <span className="composer-queued-text">
                  {q.annotations && q.annotations.length > 0
                    ? `[${q.annotations.length} 处图片批注]${q.text.trim() !== "" ? ` ${queuedTextPreview(q.text)}` : ""}`
                    : queuedTextPreview(q.text)}
                </span>
              </div>
            ))}
          </div>
        )}
      </Disclosure>
      <Disclosure key={`quotes:${convKey}`} open={quotes.length > 0} keepLastContent>
        {quotes.length > 0 && (
          <div className="composer-quotes" data-testid="composer-quotes">
            {quotes.length > 1 && (
              <div className="composer-quotes-head">
                <span className="muted">已引用 {quotes.length} 段助手原文</span>
                <button
                  type="button"
                  className="ui-btn ui-btn--ghost ui-btn--sm"
                  data-testid="composer-quotes-clear"
                  onClick={() => onClearQuotes?.(convKey)}
                >
                  清空
                </button>
              </div>
            )}
            {quotes.map((q) => (
              <div key={q.id} className="composer-quote-card ui-card-enter" data-testid="composer-quote-card">
                <Icon name="quote" size="sm" className="composer-quote-icon" />
                <span className="composer-quote-text" title={q.text}>
                  {quotePreview(q.text)}
                </span>
                <button
                  type="button"
                  className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon composer-quote-del"
                  aria-label="移除该条引用"
                  data-testid="composer-quote-remove"
                  onClick={() => onRemoveQuote?.(q.id)}
                >
                  <Icon name="close" size="sm" />
                </button>
              </div>
            ))}
          </div>
        )}
      </Disclosure>
      <Disclosure key={`annots:${convKey}`} open={regionComments.length > 0} keepLastContent>
        {regionComments.length > 0 && (
          <div className="composer-annots" data-testid="composer-annots">
            <div className="composer-annots-head">
              <Icon name="crop" size="sm" className="composer-annot-head-icon" />
              <span className="composer-annots-title">
                图片批注 · {regionComments.length}/{MAX_REGION_COMMENTS_PER_MESSAGE} 处（{countUniqueImages(regionComments)} 张图）
              </span>
              {annotsOverCap && (
                <span className="composer-annots-over" data-testid="composer-annots-over">
                  超出上限，请删减 {regionComments.length - MAX_REGION_COMMENTS_PER_MESSAGE} 处后再发
                </span>
              )}
              <span className="spacer" />
              <button
                type="button"
                className="ui-btn ui-btn--ghost ui-btn--sm"
                data-testid="composer-annots-clear"
                onClick={() => onClearRegionComments?.(convKey)}
              >
                清空
              </button>
              <button
                type="button"
                className="ui-btn ui-btn--primary ui-btn--sm"
                data-testid="composer-send-annots"
                disabled={disabled || annotsOverCap}
                onClick={(e) => {
                  if (!e.nativeEvent.isTrusted) return;
                  if (disabled || regionComments.length === 0) return;
                  if (regionComments.length > MAX_REGION_COMMENTS_PER_MESSAGE) {
                    showError(`当前有 ${regionComments.length} 处图片批注，超出单次 ${MAX_REGION_COMMENTS_PER_MESSAGE} 处上限，请删减后再发送`);
                    return;
                  }
                  const rawText = value;
                  if (containsLoginSecret(rawText)) {
                    updateValue("");
                    onSlash?.("/login");
                    showError("为防止密钥留在聊天记录中，请直接在登录弹窗内填写凭据");
                    return;
                  }
                  const sentQuotes = quotes;
                  const sentAnnots = regionComments;
                  const hasQuotes = sentQuotes.length > 0;
                  const text = formatQuotedMessage(sentQuotes, rawText);
                  const annotations = stripDraftAnnotations(sentAnnots);
                  const targetKey = convKey;
                  const sendRepoEpoch = repoEpoch;
                  updateValue("");
                  if (hasQuotes) onClearQuotes?.(targetKey);
                  onClearRegionComments?.(targetKey);
                  setError(null);
                  setInFlight((n) => n + 1);
                  void rpc
                    .call("conv.send", { convKey: targetKey, text, annotations })
                    .then(
                      () => {
                        if (repoEpoch !== sendRepoEpoch) return;
                        if (convKeyRef.current === targetKey) setInFlight((n) => Math.max(0, n - 1));
                      },
                      (err) => {
                        if (repoEpoch !== sendRepoEpoch) return;
                        const existing = drafts.get(targetKey) ?? "";
                        const restored = rawText === "" ? existing : existing.trim() === "" ? rawText : `${rawText}\n${existing}`;
                        if (restored !== "") drafts.set(targetKey, restored);
                        if (hasQuotes) onRestoreQuotes?.(targetKey, sentQuotes);
                        onRestoreRegionComments?.(targetKey, sentAnnots);
                        if (convKeyRef.current === targetKey) {
                          setInFlight((n) => Math.max(0, n - 1));
                          setValue(restored);
                          showError(errText(err));
                        }
                      },
                    );
                }}
              >
                <Icon name="send" size="sm" />
                {running ? "排队发送批注" : "发送批注"}
              </button>
            </div>
            <div className="composer-annot-list">
              {regionComments.map((a, idx) => (
                <div key={a.id} className="composer-annot-item ui-card-enter" data-testid="composer-annot-item">
                  <span className="ui-badge composer-annot-num">#{idx + 1}</span>
                  <button
                    type="button"
                    className="composer-annot-file"
                    title={`查看 ${a.rel}`}
                    onClick={() => onJumpToImage?.(a.root, a.rel)}
                  >
                    {shortImageName(a.rel)}
                  </button>
                  <span className="composer-annot-text" title={a.comment}>
                    {regionCommentPreview(a.comment)}
                  </span>
                  <button
                    type="button"
                    className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon composer-annot-del"
                    aria-label={`移除批注 #${idx + 1}`}
                    data-testid="composer-annot-remove"
                    onClick={() => onRemoveRegionComment?.(a.id)}
                  >
                    <Icon name="close" size="sm" />
                  </button>
                </div>
              ))}
            </div>
          </div>
        )}
      </Disclosure>
      <textarea
        ref={inputRef}
        className="ui-textarea"
        data-testid="composer-input"
        rows={2}
        value={value}
        disabled={disabled}
        placeholder={
          disabled
            ? "数据目录暂不可达，恢复后可继续对话"
            : regionComments.length > 0
              ? "可选：补充整体说明，或直接按 Enter / 点击发送批注"
              : quotes.length > 0
                ? "写下针对引用内容的追问或纠正（Enter 发送，Shift+Enter 换行）"
                : running
                  ? "回合进行中：消息会排队，这批工具跑完后送达（Enter 发送，⌘. 停止）"
                  : placeholder
        }
        onChange={(e) => updateValue(e.target.value)}
        onKeyDown={(e) => {
          if (!e.nativeEvent.isTrusted) return;
          if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing || e.keyCode === 229) return;
          // N51：Enter 只用来发送，换行走 Shift+Enter。不可发 / 空白时不发，也不能放行默认动作——
          // 否则 textarea 插进一个换行，随下一次发送带出（实测 '你好\n'）
          e.preventDefault();
          const hasAnnots = regionComments.length > 0;
          if (disabled || (value.trim() === "" && !hasAnnots)) return;
          const bare = value.trim();
          const bareLower = bare.toLowerCase();
          const hasQuotes = quotes.length > 0;
          if (!hasQuotes && !hasAnnots && (bareLower === "/model" || bareLower === "/thinking" || bareLower === "/login") && onSlash?.(bareLower)) {
            updateValue("");
            setError(null);
            return;
          }
          if (containsLoginSecret(value)) {
            updateValue("");
            onSlash?.("/login");
            showError("为防止密钥留在聊天记录中，请直接在登录弹窗内填写凭据");
            return;
          }
          if (regionComments.length > MAX_REGION_COMMENTS_PER_MESSAGE) {
            showError(`当前有 ${regionComments.length} 处图片批注，超出单次 ${MAX_REGION_COMMENTS_PER_MESSAGE} 处上限，请删减后再发送`);
            return;
          }
          const rawText = value;
          const sentQuotes = quotes;
          const sentAnnots = regionComments;
          const text = formatQuotedMessage(sentQuotes, rawText);
          const payload = hasAnnots
            ? { convKey, text, annotations: stripDraftAnnotations(sentAnnots) }
            : { convKey, text };
          const targetKey = convKey;
          const sendRepoEpoch = repoEpoch;
          updateValue("");
          if (hasQuotes) onClearQuotes?.(targetKey);
          if (hasAnnots) onClearRegionComments?.(targetKey);
          setError(null);
          setInFlight((n) => n + 1);
          void rpc
            .call("conv.send", payload)
            .then(
              () => {
                if (repoEpoch !== sendRepoEpoch) return;
                if (convKeyRef.current === targetKey) setInFlight((n) => Math.max(0, n - 1));
              },
              (err) => {
                if (repoEpoch !== sendRepoEpoch) return;
                // 被拒收：无损合并回输入框并恢复引用与批注草稿（不覆盖用户中途新输入的内容）
                const existing = drafts.get(targetKey) ?? "";
                const restored = rawText === "" ? existing : existing.trim() === "" ? rawText : `${rawText}\n${existing}`;
                if (restored !== "") drafts.set(targetKey, restored);
                if (hasQuotes) onRestoreQuotes?.(targetKey, sentQuotes);
                if (hasAnnots) onRestoreRegionComments?.(targetKey, sentAnnots);
                if (convKeyRef.current === targetKey) {
                  setInFlight((n) => Math.max(0, n - 1));
                  setValue(restored);
                  showError(errText(err));
                }
              },
            );
        }}
      />
      <Disclosure key={`err:${convKey}`} open={error !== null} keepLastContent>
        {error && (
          <div key={errNonce} className="composer-err-bar ui-error-shake" data-testid="composer-error" role="alert">
            <Icon name="alert" size="sm" />
            <span>{error}</span>
            <span className="spacer" />
            <button type="button" className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon" aria-label="关闭发送错误提示" onClick={() => setError(null)}>
              <Icon name="close" size="sm" />
            </button>
          </div>
        )}
      </Disclosure>
      <div className="composer-row">
        <span className="muted composer-target" data-testid="composer-target" title={target}>
          {target}
        </span>
        {toolbar}
        <span className="spacer" />
        {running && (
          <FloatingTooltip
            label={<><span>停止当前回合</span><kbd className="ui-kbd">⌘.</kbd></>}
            renderTrigger={(tip) => (
              <button
                type="button"
                ref={tip.ref}
                {...tip.props}
                className="ui-btn ui-btn--ghost ui-btn--sm ui-confirm-enter"
                data-testid="composer-stop"
                disabled={stopping}
                onClick={(e) => {
                  if (!e.nativeEvent.isTrusted) return;
                  const targetKey = convKey;
                  setStopping(true);
                  setError(null);
                  void rpc.call("conv.interrupt", { convKey: targetKey, turnId: turnId ?? "" }).catch((err) => {
                    if (convKeyRef.current !== targetKey) return;
                    setStopping(false);
                    showError(errText(err));
                  });
                }}
              >
                {stopping ? <span className="ui-spinner" /> : <Icon name="stop" size="sm" />}
                {stopping ? "正在停止…" : "停止"}
              </button>
            )}
          />
        )}
        <button
          type="button"
          className="ui-btn ui-btn--primary ui-btn--sm"
          data-testid="composer-send"
          disabled={!canSend}
          onClick={(e) => {
            if (!e.nativeEvent.isTrusted) return;
            const rawText = value;
            const bare = rawText.trim();
            const bareLower = bare.toLowerCase();
            const hasAnnots = regionComments.length > 0;
            if (disabled || (bare === "" && !hasAnnots)) return;
            const hasQuotes = quotes.length > 0;
            if (!hasQuotes && !hasAnnots && (bareLower === "/model" || bareLower === "/thinking" || bareLower === "/login") && onSlash?.(bareLower)) {
              updateValue("");
              setError(null);
              return;
            }
            if (containsLoginSecret(rawText)) {
              updateValue("");
              onSlash?.("/login");
              showError("为防止密钥留在聊天记录中，请直接在登录弹窗内填写凭据");
              return;
            }
            if (regionComments.length > MAX_REGION_COMMENTS_PER_MESSAGE) {
              showError(`当前有 ${regionComments.length} 处图片批注，超出单次 ${MAX_REGION_COMMENTS_PER_MESSAGE} 处上限，请删减后再发送`);
              return;
            }
            const sentQuotes = quotes;
            const sentAnnots = regionComments;
            const text = formatQuotedMessage(sentQuotes, rawText);
            const targetKey = convKey;
            const sendRepoEpoch = repoEpoch;
            const payload = hasAnnots
              ? { convKey: targetKey, text, annotations: stripDraftAnnotations(sentAnnots) }
              : { convKey: targetKey, text };
            updateValue("");
            if (hasQuotes) onClearQuotes?.(targetKey);
            if (hasAnnots) onClearRegionComments?.(targetKey);
            setError(null);
            setInFlight((n) => n + 1);
            void rpc
              .call("conv.send", payload)
              .then(
                () => {
                  if (repoEpoch !== sendRepoEpoch) return;
                  if (convKeyRef.current === targetKey) setInFlight((n) => Math.max(0, n - 1));
                },
                (err) => {
                  if (repoEpoch !== sendRepoEpoch) return;
                  const existing = drafts.get(targetKey) ?? "";
                  const restored = rawText === "" ? existing : existing.trim() === "" ? rawText : `${rawText}\n${existing}`;
                  if (restored !== "") drafts.set(targetKey, restored);
                  if (hasQuotes) onRestoreQuotes?.(targetKey, sentQuotes);
                  if (hasAnnots) onRestoreRegionComments?.(targetKey, sentAnnots);
                  if (convKeyRef.current === targetKey) {
                    setInFlight((n) => Math.max(0, n - 1));
                    setValue(restored);
                    showError(errText(err));
                  }
                },
              );
          }}
        >
          <IconSwap
            active={inFlight > 0 ? "busy" : "idle"}
            items={[
              { key: "idle", icon: <Icon name="arrow-up" size="sm" /> },
              { key: "busy", icon: <span className="ui-spinner" /> },
            ]}
          />
          {running ? "排队" : "发送"}
        </button>
      </div>
    </div>
  );
}
