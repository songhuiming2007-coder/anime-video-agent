// 期与企划导航域组件：期/企划侧栏列表（EpisodeList）、企划中栏头（ProjectHeader）与期作业事件时间线（Timeline）。
import { useEffect, useState } from "react";
import type { ConvKey, ConvSnapshot, CreatedEpisode, EpisodesList, EpisodeSummary, ProjectSummary } from "../shared/protocol";
import { eventLabel } from "../shared/fold";
import { formatRelTime } from "../shared/relTime";
import { filterEpisodes, groupByStep } from "../shared/episodeView";
import { filterProject, plainEpisodes, progressSegments, projectBadges, projectTitle, timeline, volumeRows, volumeStage } from "../shared/projectView";
import { isCheckNotPassed, jobLabel, jobStateLabel } from "../shared/jobBar";
import { Icon } from "./icons";
import { Disclosure, SegmentedBar, useCountBump } from "./motion";
import { NewProjectForm, NewVolumeForm } from "./NewEpisodeForm";
import type { RpcClient } from "./rpc";
import { SessionList } from "./SessionList";
import type { EpisodeState } from "./store";
import { readEpisodeView, saveEpisodeView, type EpisodeViewPref } from "./theme";
import { Badge, StatusDot } from "./ui";

function GroupCount({ value }: { value: number }) {
  const bump = useCountBump(value);
  return (
    <span className="ui-count" data-bump={bump ? "1" : undefined}>
      {value}
    </span>
  );
}

/** 侧栏头部（D4）：搜索框 + 视图切换 + 期总数；视图偏好与主题同一份 localStorage 纪律（§3.3） */
export function EpisodeList({ rpc, list, active, activeProject, showIdea, onOpen, onOpenProject, onCreatedVolume, onIdea, stale, convPhase, titles, openCards, onConvChanged, onIdeaSavedCount, onIdeaFresh, onIdeaEntered }: { rpc: RpcClient; list: EpisodesList | null; active: string | null; activeProject: string | null; showIdea: boolean; onOpen: (k: string) => void; onOpenProject: (projKey: string) => void; onCreatedVolume: (created: CreatedEpisode) => void; onIdea: () => void; stale: boolean; convPhase: ConvSnapshot["phase"]; titles: number; openCards: number; onConvChanged: () => void; onIdeaSavedCount: (n: number) => void; onIdeaFresh: () => void; onIdeaEntered: () => void }) {
  const idea = list?.idea ?? null;
  const [query, setQuery] = useState("");
  const [view, setView] = useState<EpisodeViewPref>(() => readEpisodeView());
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [projOpen, setProjOpen] = useState<Record<string, boolean>>({});
  const [sessCollapsed, setSessCollapsed] = useState<Record<string, boolean>>({});
  const [ideaCollapsed, setIdeaCollapsed] = useState(false);
  const [projSessCollapsed, setProjSessCollapsed] = useState<Record<string, boolean>>({});
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const tick = () => setNow(Date.now());
    const t = setInterval(tick, 60_000);
    document.addEventListener("visibilitychange", tick);
    return () => {
      clearInterval(t);
      document.removeEventListener("visibilitychange", tick);
    };
  }, []);
  const chooseView = (v: EpisodeViewPref) => {
    setView(v);
    saveEpisodeView(v);
  };
  const eps = list ? filterEpisodes(list.episodes, query) : [];
  const projects = list ? list.projects.map((p) => filterProject(p, query)).filter((p): p is ProjectSummary => p !== null) : [];
  const plain = list ? plainEpisodes(eps, list.projects) : [];
  const row = (e: EpisodeSummary, label: string = e.epKey) => {
    const sessOpen = !showIdea && e.epKey === active && !stale && !sessCollapsed[e.epKey];
    return (
      <div key={e.epKey}>
        {epRow(e, label)}
        <Disclosure open={sessOpen}>
          <SessionList rpc={rpc} convKey={`ep:${e.epKey}` as ConvKey} phase={convPhase} titles={titles} openCards={openCards} active={sessOpen} now={now} onChanged={onConvChanged} />
        </Disclosure>
      </div>
    );
  };
  const epRow = (e: EpisodeSummary, label: string) => {
    const isActive = !showIdea && e.epKey === active;
    return (
      <button
        className="ui-row ep"
        aria-current={isActive ? "true" : undefined}
        aria-expanded={isActive && !sessCollapsed[e.epKey] ? "true" : undefined}
        onClick={() => {
          if (isActive) setSessCollapsed((c) => ({ ...c, [e.epKey]: !c[e.epKey] }));
          else { setSessCollapsed((c) => ({ ...c, [e.epKey]: false })); onOpen(e.epKey); }
        }}
        title={label !== e.epKey ? e.epKey : undefined}
        data-testid="episode"
        data-ep={e.epKey}
      >
        <span className="ep-line">
          <span className="ep-name">{label}</span>
          <span className="ep-time" title="期目录顶层最近变动">
            {formatRelTime(e.mtimeMs, now)}
          </span>
        </span>
        <span className="ep-step">
          {e.conv?.running && (
            <span className="ui-badge ui-badge--wait" data-testid="conv-running">
              运行中
            </span>
          )}
          {e.conv && e.conv.openRequests > 0 && (
            <span className="ui-badge ui-badge--wait" data-testid="conv-open">
              {e.conv.openRequests} 张卡待答
            </span>
          )}
          {e.currentStep === null && <StatusDot tone="unknown" />}
          <span className="ep-step-text">{e.currentStep ?? "…"}</span>
        </span>
      </button>
    );
  };
  const isOpen = (p: ProjectSummary): boolean =>
    query.trim() !== "" || (projOpen[p.projKey] ?? (activeProject === p.projKey || p.members.some((m) => m.epKey === active)));
  const card = (p: ProjectSummary) => {
    const opened = isOpen(p);
    const b = projectBadges(p);
    const segs = progressSegments(p);
    const sessCur = !showIdea && activeProject === p.projKey;
    return (
      <div key={`proj:${p.projKey}`} className="proj-card" data-testid="project" data-proj={p.projKey}>
        <div className="proj-head">
          <button className="proj-toggle" aria-expanded={opened} onClick={() => setProjOpen((o) => ({ ...o, [p.projKey]: !opened }))} title={p.projKey} data-testid="project-toggle">
            <span className="ui-chev" data-open={opened ? "1" : "0"}>
              <Icon name="chevron-right" size="sm" />
            </span>
            <span className="proj-name">{projectTitle(p)}</span>
            {!p.hasProjectFile && (
              <span className="ui-badge" data-testid="project-unplanned">
                未立项
              </span>
            )}
          </button>
          <button
            className="proj-sess"
            aria-current={sessCur ? "true" : undefined}
            aria-expanded={sessCur && !projSessCollapsed[p.projKey] ? "true" : undefined}
            onClick={() => {
              if (sessCur) setProjSessCollapsed((c) => ({ ...c, [p.projKey]: !c[p.projKey] }));
              else {
                setProjSessCollapsed((c) => ({ ...c, [p.projKey]: false }));
                onOpenProject(p.projKey);
              }
            }}
            data-testid="project-session"
          >
            企划会话
          </button>
        </div>
        {(b.running || b.cards > 0 || b.stops > 0) && (
          <div className="proj-sub">
            {b.running && (
              <span className="ui-badge ui-badge--wait" data-testid="conv-running">
                运行中
              </span>
            )}
            {b.cards > 0 && (
              <span className="ui-badge ui-badge--wait" data-testid="project-cards">
                {b.cards} 张卡待答
              </span>
            )}
            {b.stops > 0 && (
              <span className="muted" data-testid="project-stops">
                待处理 {b.stops}
              </span>
            )}
          </div>
        )}
        {segs.length > 0 ? (
          <div className="proj-bar" title="每卷一段：绿 = 待发布(09)、橙 = 待人处理、蓝 = 进行中" data-testid="project-bar">
            {segs.map((s) => (
              <span key={s.label} className={`proj-seg seg-${s.stage}`} title={s.title} data-stage={s.stage} />
            ))}
          </div>
        ) : (
          <div className="proj-empty muted">还没有卷</div>
        )}
        <Disclosure open={sessCur && !stale && !projSessCollapsed[p.projKey]}>
          <SessionList rpc={rpc} convKey={`proj:${p.projKey}` as ConvKey} phase={convPhase} titles={titles} openCards={openCards} active={sessCur && !stale && !projSessCollapsed[p.projKey]} now={now} onChanged={onConvChanged} />
        </Disclosure>
        <Disclosure open={opened}>
          <div className="proj-vols" data-testid="project-volumes">
            {volumeRows(p).map((r) => row(r.e, r.label))}
            <NewVolumeForm rpc={rpc} target={{ projKey: p.projKey }} onCreated={onCreatedVolume} />
          </div>
        </Disclosure>
      </div>
    );
  };
  const stepItems = [
    ...plain.map((e) => ({ e, label: e.epKey, isBlocked: e.isBlocked, currentStep: e.currentStep, conv: e.conv })),
    ...projects.flatMap((p) => volumeRows(p).map((r) => ({ e: r.e, label: `${projectTitle(p)} · ${r.label}`, isBlocked: r.e.isBlocked, currentStep: r.e.currentStep, conv: r.e.conv }))),
  ];
  const emptyProjects = projects.filter((p) => p.members.length === 0);
  const visibleCount = stepItems.length;
  const countBump = useCountBump(visibleCount);
  const nothing = plain.length === 0 && projects.length === 0;
  return (
    <div className="episodes" data-testid="episodes">
      <div className="side-head">
        <div className="ui-search ui-search--clearable">
          <Icon name="search" size="sm" />
          <input
            className="ui-input"
            placeholder="搜索期名或企划（⌘K）"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape" && query !== "") {
                e.preventDefault();
                setQuery("");
              }
            }}
            data-testid="ep-search"
          />
          <button
            type="button"
            className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon ui-search-clear"
            data-visible={query !== "" ? "1" : "0"}
            tabIndex={query !== "" ? undefined : -1}
            aria-hidden={query === "" || undefined}
            aria-label="清空搜索"
            onClick={() => setQuery("")}
            data-testid="ep-search-clear"
          >
            <Icon name="close" size="sm" />
          </button>
        </div>
        <div className="side-head-row">
          <SegmentedBar activeKey={view} label="期列表视图">
            <button type="button" aria-pressed={view === "time"} onClick={() => chooseView("time")}>
              按时间
            </button>
            <button type="button" aria-pressed={view === "step"} onClick={() => chooseView("step")}>
              按工序
            </button>
          </SegmentedBar>
          <span className="spacer" />
          {stale && (
            <span className="ui-badge" data-testid="stale-mark">
              陈旧
            </span>
          )}
          {list && (
            <span className="ui-count" data-bump={countBump ? "1" : undefined}>
              {visibleCount}
            </span>
          )}
        </div>
      </div>
      <button
        className="ui-row ep"
        aria-current={showIdea ? "true" : undefined}
        aria-expanded={showIdea && !ideaCollapsed ? "true" : undefined}
        onClick={() => {
          if (showIdea) setIdeaCollapsed((v) => !v);
          else {
            setIdeaCollapsed(false);
            onIdea();
          }
        }}
        data-testid="idea"
      >
        <span className="ep-line">
          <span className="ep-name">选题</span>
        </span>
        <span className="ep-step">
          {idea?.running && (
            <span className="ui-badge ui-badge--wait" data-testid="conv-running">
              运行中
            </span>
          )}
          {idea !== null && idea.openRequests > 0 && (
            <span className="ui-badge ui-badge--wait" data-testid="conv-open">
              {idea.openRequests} 张卡待答
            </span>
          )}
        </span>
      </button>
      <Disclosure open={showIdea && !stale && !ideaCollapsed}>
        <SessionList rpc={rpc} convKey="idea" phase={convPhase} titles={titles} openCards={openCards} active={showIdea && !stale && !ideaCollapsed} now={now} onChanged={onConvChanged} onRowsLoaded={onIdeaSavedCount} onFresh={onIdeaFresh} onEntered={onIdeaEntered} />
      </Disclosure>
      <NewProjectForm rpc={rpc} onCreated={onOpenProject} />
      {!list && (
        <div className="ui-skeleton-stack" aria-label="加载中">
          <div className="ui-skeleton ui-skeleton--lg" />
          <div className="ui-skeleton ui-skeleton--md" />
          <div className="ui-skeleton ui-skeleton--sm" />
        </div>
      )}
      {list && query.trim() !== "" && nothing && <div className="side-empty">没有匹配的期或企划</div>}
      {list && query.trim() === "" && nothing && (
        <div className="side-empty">还没有期目：可以先在「选题」聊聊想法，或点上方「新建一期」开工。</div>
      )}
      <div key={view} className="ui-fade-swap">
        {view === "time" && timeline(plain, projects).map((i) => (i.kind === "episode" ? row(i.e) : card(i.p)))}
        {view === "step" && (
          <>
            {groupByStep(stepItems).map((g) => (
              <div key={g.key}>
                <button type="button" className="ui-section" aria-expanded={!collapsed[g.key]} onClick={() => setCollapsed((c) => ({ ...c, [g.key]: !c[g.key] }))}>
                  <span className="ui-chev" data-open={!collapsed[g.key] ? "1" : "0"}>
                    <Icon name="chevron-right" size="sm" />
                  </span>
                  {g.label}
                  <GroupCount value={g.items.length} />
                </button>
                <Disclosure open={!collapsed[g.key]}>
                  <div>{g.items.map((x) => row(x.e, x.label))}</div>
                </Disclosure>
              </div>
            ))}
            {emptyProjects.length > 0 && (
              <div>
                <button type="button" className="ui-section" aria-expanded={!collapsed.emptyProj} onClick={() => setCollapsed((c) => ({ ...c, emptyProj: !c.emptyProj }))}>
                  <span className="ui-chev" data-open={!collapsed.emptyProj ? "1" : "0"}>
                    <Icon name="chevron-right" size="sm" />
                  </span>
                  未建卷企划
                  <GroupCount value={emptyProjects.length} />
                </button>
                <Disclosure open={!collapsed.emptyProj}>
                  <div>{emptyProjects.map((p) => card(p))}</div>
                </Disclosure>
              </div>
            )}
          </>
        )}
      </div>
      {list && list.hiddenUnderscore > 0 && <div className="muted">另有 {list.hiddenUnderscore} 个隐藏目录（_ 开头）</div>}
    </div>
  );
}

/** D81：企划会话的中栏头部（只展示相对顶部会话头的增量信息：合集/未立项/卷表/提示） */
export function ProjectHeader({ p, projKey }: { p: ProjectSummary | null; projKey: string }) {
  const m = p?.meta ?? null;
  const rows = p ? volumeRows(p) : [];
  const hasMeta = Boolean((p && !p.hasProjectFile) || m?.collection || m?.error || rows.length > 0 || (m?.hints.length ?? 0) > 0);
  if (!hasMeta) return null;
  return (
    <div className="status proj-status ui-fade-swap" role="group" aria-label="企划信息" data-testid="project-head" data-proj={projKey}>
      {((p && !p.hasProjectFile) || m?.collection) && (
        <div className="status-step">
          {p && !p.hasProjectFile && <span className="ui-badge">未立项</span>}
          {m?.collection && <span className="proj-status-coll">合集 · {m.collection}</span>}
        </div>
      )}
      {p && !p.hasProjectFile && <div className="muted">还没有 00-project.md：在这里和 ava 定总纲与卷表，写入前会弹卡给你看差异。</div>}
      {m?.error && (
        <div className="error" data-testid="project-meta-error">
          卷表解析失败：{m.error}
        </div>
      )}
      {rows.length > 0 && (
        <ul className="proj-status-vols" data-testid="project-head-volumes">
          {rows.map((r) => {
            const st = volumeStage(r.e);
            return (
              <li key={r.e.epKey} title={r.e.epKey}>
                <span className="proj-status-vol">{r.label}</span>
                {st === "stop" && <span className="ui-badge ui-badge--warn">待处理</span>}
                {st === "done" && <span className="ui-badge ui-badge--ok">待发布</span>}
                <span className="muted">{r.e.currentStep ?? "…"}</span>
              </li>
            );
          })}
        </ul>
      )}
      {m?.hints.map((h) => (
        <div className="muted" key={h} data-testid="project-hint">
          <Icon name="info" size="sm" />
          {h}
        </div>
      ))}
    </div>
  );
}

const JOB_TONE: Record<string, "ok" | "danger" | "warn" | "wait" | undefined> = {
  succeeded: "ok",
  failed: "danger",
  blocked: "warn",
  running: "wait",
  pending: undefined,
};

/** D39 C4：时间线收成预览列底部的一行摘要（作业 / 失败 / 事件计数），点开才展开（上限 40vh）。 */
export function Timeline({ ep, open, onToggle }: { ep: EpisodeState; open: boolean; onToggle: () => void }) {
  const nonJob = ep.events.filter((e) => e.kind.startsWith("approval_") || e.kind === "unknown" || e.kind === "human_time_recorded" || e.kind.startsWith("script_save"));
  const failed = ep.jobs.filter((j) => j.state === "failed" && !isCheckNotPassed(j)).length;
  const jobsBump = useCountBump(ep.jobs.length);
  const failedBump = useCountBump(failed);
  const eventsBump = useCountBump(nonJob.length);
  const bodyId = `timeline-body-${ep.epKey}`;
  return (
    <footer className="timeline" data-testid="timeline">
      <div className="timeline-head">
        <button className="ui-btn ui-btn--ghost ui-btn--sm" aria-expanded={open} aria-controls={bodyId} onClick={onToggle} data-testid="timeline-toggle">
          <span className="ui-chev" data-open={open ? "1" : "0"}>
            <Icon name="chevron-right" size="sm" />
          </span>
          时间线
        </button>
        <span className="ui-badge" data-bump={jobsBump ? "1" : undefined}>作业 {ep.jobs.length}</span>
        {failed > 0 && <span className="ui-badge ui-badge--danger" data-bump={failedBump ? "1" : undefined}>失败 {failed}</span>}
        {ep.degradedNotices.length > 0 && <span className="ui-badge ui-badge--warn">有遗漏</span>}
        <span className="ui-badge" data-bump={eventsBump ? "1" : undefined}>事件 {nonJob.length}</span>
      </div>
      <Disclosure open={open} keepMounted>
        <div className="timeline-body" id={bodyId}>
          <div className="notice">
            <Icon name="info" size="sm" />
            事件日志可能存在少量延迟或遗漏；当前进度以顶部工序为准
          </div>
          {ep.eventsMeta.truncatedHead && <div className="notice">更早的作业记录未载入</div>}
          {ep.degradedNotices.map((d) => (
            <div key={d.at} className="notice notice--warn" data-testid="degraded">
              事件日志熔断期间漏记 {d.droppedDuringCircuit} 条记录 · {d.at}
            </div>
          ))}
          <ul className="jobs">
            {ep.jobs.map((j) => (
              <li key={j.jobId} className={`job ${j.state}`} data-testid="job">
                <span className="job-state">
                  {isCheckNotPassed(j) ? <Badge tone="warn">未通过</Badge> : <Badge tone={JOB_TONE[j.state]}>{jobStateLabel(j.state)}</Badge>}
                </span>
                <span>{jobLabel(j.command)}</span>
                <code className="muted">{j.command ?? j.jobId}</code>
                {j.returncode !== null && j.returncode !== 0 && <span className="muted">退出码 {j.returncode}</span>}
                {j.durationS !== null && <span className="muted">{j.durationS}s</span>}
                {j.noFollowupEvents && <span className="warn">未见后续进度</span>}
                {j.finishedEventMissing && <span className="warn">进程已结束，未收到完成事件</span>}
                {j.message && j.message !== "退出码 0" && <span className="muted">{j.message}</span>}
                {j.state === "failed" && j.stderrTail && <pre className="stderr">{j.stderrTail}</pre>}
              </li>
            ))}
          </ul>
          {nonJob.length > 0 && (
            <ul className="events">
              {nonJob.map((e) => (
                <li key={e.event_id}>
                  <span className="muted">{e.timestamp}</span> {eventLabel(e)}
                </li>
              ))}
            </ul>
          )}
          {(ep.eventsMeta.malformed > 0 || ep.eventsMeta.episodeFieldMismatch > 0) && (
            <div className="muted">
              格式异常记录 {ep.eventsMeta.malformed} 条；归属不一致 {ep.eventsMeta.episodeFieldMismatch} 条
            </div>
          )}
        </div>
      </Disclosure>
    </footer>
  );
}
