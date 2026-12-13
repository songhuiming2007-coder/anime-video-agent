// D71（人选方案 A）：顶栏下的全局常驻作业条。活跃期有作业在跑或排队时出现，结束即平滑收起。
// 只读：数据是活跃期 events.jsonl 的折叠（ep.jobs），本组件不发任何 RPC；「看进度」只展开预览区与时间线。
import { useEffect, useState } from "react";
import { activeJobs, elapsedText, jobLabel, jobStateLabel } from "../shared/jobBar";
import type { JobView } from "../shared/protocol";
import { FloatingTooltip } from "./floating";
import { Icon } from "./icons";
import { Disclosure, IconSwap } from "./motion";
import { StatusDot } from "./ui";

export function JobBar({ jobs, onShowProgress }: { jobs: readonly JobView[]; onShowProgress: () => void }) {
  const list = activeJobs(jobs);
  const ticking = list.some((j) => j.state === "running" && !j.finishedEventMissing);
  const [now, setNow] = useState(() => Date.now());
  // 只在有存活作业在跑时每秒走一次表；进程已失踪或全在排队时不开计时器
  useEffect(() => {
    if (!ticking) return;
    setNow(Date.now());
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [ticking]);

  const head = list[0] ?? null;
  const gone = head?.finishedEventMissing ?? false;
  const elapsed = head && head.state === "running" && !gone ? elapsedText(head.startedAt, now) : null;
  const restTip = list.length > 1 ? list.slice(1).map((j) => `${jobLabel(j.command)}（${j.command ?? j.jobId}）`).join("、") : "";

  return (
    <Disclosure open={list.length > 0} keepLastContent>
      {head !== null && (
        <div className={gone ? "jobbar jobbar--warn ui-card-enter" : "jobbar ui-card-enter"} data-testid="jobbar" role="status" aria-live="polite">
          <IconSwap
            active={gone ? "gone" : head.state === "running" ? "running" : "pending"}
            items={[
              { key: "gone", icon: <Icon name="alert" size="sm" /> },
              { key: "running", icon: <span className="ui-spinner" /> },
              { key: "pending", icon: <StatusDot tone="wait" /> },
            ]}
          />
          <span className="jobbar-state">{gone ? "进程已结束，未收到完成事件" : jobStateLabel(head.state)}</span>
          <code className="jobbar-cmd" data-testid="jobbar-cmd" title={`${jobLabel(head.command)} · ${head.command ?? head.jobId}`}>
            {head.command ?? head.jobId}
          </code>
          {elapsed !== null && (
            <span className="muted jobbar-elapsed" data-testid="jobbar-elapsed">
              已运行 {elapsed}
            </span>
          )}
          {list.length > 1 && (
            <FloatingTooltip
              label={`另有 ${list.length - 1} 项等待中：${restTip}`}
              renderTrigger={(trigger) => (
                <span ref={trigger.ref} {...trigger.props} className="muted jobbar-more" data-testid="jobbar-more">
                  +{list.length - 1}
                </span>
              )}
            />
          )}
          <span className="jobbar-sp" />
          <button type="button" className="ui-btn ui-btn--ghost ui-btn--sm" data-testid="jobbar-progress" onClick={onShowProgress}>
            看进度
          </button>
        </div>
      )}
    </Disclosure>
  );
}
