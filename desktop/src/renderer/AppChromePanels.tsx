// App 壳层状态与外观浮层组件：致命诊断页、环境健康面板、偏好设置菜单与预览折叠轨道。
import { useState } from "react";
import type { Health, Provenance } from "../shared/protocol";
import type { ReadyInfo } from "./sessionHeaderLogic";
import { CopyButton } from "./copy";
import { FloatingPopover, FloatingTooltip } from "./floating";
import { Icon } from "./icons";
import { CheckMark, Collapsible, SegmentedBar } from "./motion";
import type { PreviewTarget } from "./PreviewPane";
import type { RpcClient } from "./rpc";
import {
  ACCENTS,
  applyAccent,
  applyTheme,
  readAccent,
  readTheme,
  saveAccent,
  saveTheme,
  type Accent,
  type Theme,
} from "./theme";

export function FatalPanel({ text }: { text: string }) {
  const headline = text.split("\n")[0] || "后台服务连续异常退出";
  return (
    <div className="fatal" data-testid="fatal">
      <h2>后台服务连续异常退出，已停止自动重启</h2>
      <p>{headline}。当前窗口已断开连接，请复制诊断信息排查后完全退出并重新打开 AVA。</p>
      <div className="ui-card-actions">
        <CopyButton text={text} label="复制诊断信息" testId="fatal-copy" />
      </div>
      <Collapsible summary="查看详细日志" defaultOpen>
        <pre data-testid="fatal-detail">{text}</pre>
      </Collapsible>
    </div>
  );
}

export function SessionNotes({ info, keyProblem, onOpenLogin }: { info: ReadyInfo; keyProblem: string | null; onOpenLogin?: () => void }) {
  const showKeyProblem = keyProblem !== null && info.llm === "degraded";
  if (info.llm !== "degraded" && !showKeyProblem) return null;
  return (
    <div className="session-notes ui-card-enter" data-testid="session-notes">
      {info.llm === "degraded" && (
        <div className="session-notes-row">
          <div className="warn" data-testid="llm-degraded">
            模型未就绪：{info.degradeReason ?? "未知原因"}
          </div>
          {onOpenLogin && (
            <button type="button" className="ui-btn ui-btn--sm" onClick={onOpenLogin}>
              配置登录
            </button>
          )}
        </div>
      )}
      {showKeyProblem && (
        <div className="muted" data-testid="key-problem">
          {keyProblem}
        </div>
      )}
    </div>
  );
}

export function reachLabel(r: Health["reach"]): string {
  switch (r) {
    case "ok":
      return "正常";
    case "permission-denied":
      return "数据目录无访问权限";
    case "volume-unmounted":
      return "外置数据盘未挂载";
    case "skeleton-incomplete":
      return "数据目录结构不完整";
    case "missing":
      return "数据目录未找到";
    default:
      return "数据目录不可达";
  }
}

function provenanceDetail(p: Provenance): string {
  switch (p.kind) {
    case "dev":
      return "开发模式";
    case "consistent":
      return `与仓库一致（${p.gitHead.slice(0, 8)}）`;
    case "dirty":
      return `含未提交改动（基线 ${p.gitHead.slice(0, 8)}）`;
    case "stale":
      return `未按最新源码重建（构建于 ${p.gitHead.slice(0, 8)}）`;
    case "incomparable":
      return `构建提交不在本仓库（${p.gitHead.slice(0, 8)}）`;
    case "unknown":
      return `未知：${p.message}`;
  }
}

export function HealthPanel({ health, diags, linked, onChangeRepo, onClose }: { health: Health; diags: string[]; linked: boolean; onChangeRepo: () => void; onClose: () => void }) {
  const rows: [string, string, string][] = [
    ["host 连接", "后台连接", linked ? "在线" : "断开"],
    ["repoRoot", "仓库目录", health.repoRoot ?? `未就绪：${health.repoRootProblem ?? ""}`],
    ["HEAD", "代码版本", health.repoHead ? health.repoHead.slice(0, 12) : "—"],
    ["Python", "Python 解释器", health.python ?? "—"],
    ["approval 能力", "审批模块", health.capabilities.approvals ? "正常" : `受限：${health.capabilities.approvalsDetail}`],
    ["纳秒无损解析", "高精度文件校验", health.losslessJson ? "正常" : "不支持（决策条只读）"],
    ["core Code Freeze", "代码写保护", health.codeFreeze.detail],
    ["UI 构建溯源", "界面构建状态", provenanceDetail(health.buildProvenance)],
    ["数据可达性", "数据目录状态", `${reachLabel(health.reach)}${health.reachDetail ? `：${health.reachDetail}` : ""}`],
  ];
  return (
    <div className="health" data-testid="health-panel">
      <div className="health-head">
        <strong>诊断与环境</strong>
        <span className="spacer" />
        <button type="button" className="ui-btn ui-btn--ghost ui-btn--sm" data-testid="health-change-repo" onClick={onChangeRepo}>
          <Icon name="repo" size="sm" />
          切换仓库…
        </button>
        <button type="button" className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon" aria-label="收起诊断面板" onClick={onClose}>
          <Icon name="close" size="sm" />
        </button>
      </div>
      <table>
        <tbody>
          {rows.map(([rowKey, label, v]) => (
            <tr key={rowKey} data-row={rowKey}>
              <th>{label}</th>
              <td>{v}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {[...health.diagnostics, ...diags].length > 0 && <pre className="diag">{[...health.diagnostics, ...diags].join("\n")}</pre>}
    </div>
  );
}

/** 偏好设置浮层（Floating UI）：主题三档 + 6 套强调色 + 切换仓库 + 常态诊断入口；Esc 关闭且焦点回到触发按钮 */
export function ThemeMenu({
  rpc,
  onChangeRepo,
  onOpenLogin,
  showHealthEntry,
  showHealth,
  onToggleHealth,
  toolsExpanded,
  onToggleToolsExpanded,
  thinkingExpanded,
  onToggleThinkingExpanded,
}: {
  rpc: RpcClient;
  onChangeRepo: () => void;
  onOpenLogin: () => void;
  showHealthEntry: boolean;
  showHealth: boolean;
  onToggleHealth: () => void;
  toolsExpanded: boolean;
  onToggleToolsExpanded: () => void;
  thinkingExpanded: boolean;
  onToggleThinkingExpanded: () => void;
}) {
  const [theme, setTheme] = useState<Theme>(() => readTheme());
  const [accent, setAccent] = useState<Accent>(() => readAccent());
  const choose = (t: Theme) => {
    setTheme(t);
    applyTheme(t, true);
    saveTheme(t);
    void rpc.call("app.setThemeSource", { theme: t }).catch(() => undefined);
  };
  const chooseAccent = (a: Accent) => {
    setAccent(a);
    applyAccent(a, true);
    saveAccent(a);
  };
  const OPTS: [Theme, string][] = [
    ["system", "跟随系统"],
    ["light", "浅色"],
    ["dark", "深色"],
  ];
  return (
    <FloatingPopover
      placement="bottom-end"
      role="dialog"
      initialFocus={0}
      className="ui-popover theme-pop"
      testId="theme-menu"
      renderTrigger={(trigger) => (
        <FloatingTooltip
          label="偏好设置"
          disabled={trigger.open}
          renderTrigger={(tip) => (
            <button
              type="button"
              ref={(node) => {
                trigger.ref(node);
                tip.ref(node);
              }}
              {...tip.props}
              {...trigger.props}
              className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon"
              aria-label="偏好设置"
              data-testid="appearance"
            >
              <Icon name="appearance" size="sm" />
            </button>
          )}
        />
      )}
      renderContent={(close) => (
        <>
          <div className="ui-popover-title">外观</div>
          <SegmentedBar activeKey={theme} label="外观主题">
            {OPTS.map(([v, label]) => (
              <button key={v} type="button" aria-pressed={theme === v} onClick={() => choose(v)}>
                {label}
              </button>
            ))}
          </SegmentedBar>
          <div className="ui-popover-title">强调色</div>
          <div className="theme-swatches" role="group" aria-label="强调色">
            {ACCENTS.map((a) => (
              <FloatingTooltip
                key={a.id}
                label={a.label}
                placement="top"
                renderTrigger={(tip) => (
                  <button
                    type="button"
                    ref={tip.ref}
                    {...tip.props}
                    className="theme-swatch"
                    data-swatch={a.id}
                    data-testid={`accent-${a.id}`}
                    aria-label={a.label}
                    aria-pressed={accent === a.id}
                    onClick={() => chooseAccent(a.id)}
                  />
                )}
              />
            ))}
          </div>
          <div className="theme-pop-foot">
            <div className="ui-popover-title">对话显示</div>
            <button
              type="button"
              className="ui-row"
              data-testid="toggle-tools-expanded"
              aria-pressed={toolsExpanded}
              onClick={onToggleToolsExpanded}
            >
              <Icon name="terminal" size="sm" />
              <span className="ui-row-title">展开全部工具详情</span>
              <kbd className="ui-kbd">⌃O</kbd>
              <span className="model-pop-check">
                <CheckMark checked={toolsExpanded} />
              </span>
            </button>
            <button
              type="button"
              className="ui-row"
              data-testid="toggle-thinking-expanded"
              aria-pressed={thinkingExpanded}
              onClick={onToggleThinkingExpanded}
            >
              <Icon name="sparkles" size="sm" />
              <span className="ui-row-title">常驻展开思考过程</span>
              <kbd className="ui-kbd">⌃T</kbd>
              <span className="model-pop-check">
                <CheckMark checked={thinkingExpanded} />
              </span>
            </button>
          </div>
          <div className="theme-pop-foot">
            <button
              type="button"
              className="ui-row"
              data-testid="menu-open-login"
              onClick={() => {
                close();
                onOpenLogin();
              }}
            >
              <Icon name="globe" size="sm" />
              <span className="ui-row-title">服务商登录…</span>
            </button>
            <button
              type="button"
              className="ui-row"
              data-testid="change-repo"
              onClick={() => {
                close();
                onChangeRepo();
              }}
            >
              <Icon name="repo" size="sm" />
              <span className="ui-row-title">切换仓库…</span>
            </button>
            {showHealthEntry && (
              <button
                type="button"
                className="ui-row"
                data-testid="health-toggle"
                aria-pressed={showHealth}
                onClick={() => {
                  close();
                  onToggleHealth();
                }}
              >
                <Icon name="pulse" size="sm" />
                <span className="ui-row-title">诊断与环境</span>
              </button>
            )}
          </div>
        </>
      )}
    />
  );
}

/** 预览收起后的窄条（D39 S2）：整条是一个按钮，点哪儿都展开。 */
export function PreviewRail({
  target,
  attention,
  status,
  railRef,
  testId,
  onOpen,
}: {
  target: PreviewTarget | null;
  attention: boolean;
  status: "open" | "close";
  railRef: (node: HTMLElement | null) => void;
  testId?: string;
  onOpen: () => void;
}) {
  const name = target ? target.rel.split("/").pop() : null;
  return (
    <FloatingTooltip
      placement="left"
      disabled={status === "close"}
      label={<><span>{attention ? "展开预览（停机点已就绪）" : "展开预览"}</span><kbd className="ui-kbd">⌘J</kbd></>}
      renderTrigger={(trigger) => (
        <button
          ref={(node) => {
            railRef(node);
            trigger.ref(node);
          }}
          {...trigger.props}
          className="preview-rail"
          aria-controls="ava-preview"
          aria-expanded={false}
          aria-label={attention ? "展开预览（停机点已就绪）" : "展开预览"}
          onClick={onOpen}
          data-testid={testId}
          data-status={status}
          data-attention={attention ? "1" : "0"}
          inert={status === "close" ? true : undefined}
        >
          <Icon name="chevron-left" size="sm" />
          {attention && <span className="preview-rail-dot" aria-hidden="true" />}
          <span className="preview-rail-label">预览{name ? ` · ${name}` : ""}</span>
        </button>
      )}
    />
  );
}
