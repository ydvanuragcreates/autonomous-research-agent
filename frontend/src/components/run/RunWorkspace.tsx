import { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "../../api/client";
import { TERMINAL, type Approval } from "../../api/types";
import { useRun } from "../../hooks/useRun";
import { useWorkspace } from "../../hooks/useWorkspace";
import { navigate } from "../../lib/route";
import { ACTIVE_PHASES, taskLabels, taskViews } from "../../lib/runModel";
import { inspectorEnabled } from "../../lib/theme";
import { ActivityFeed } from "../activity/ActivityFeed";
import { ActionList, ApprovalCard } from "../approvals/ApprovalCard";
import { FindingsAnalysis } from "../evidence/FindingsAnalysis";
import { SourcesExplorer } from "../evidence/SourcesExplorer";
import { TechnicalInspector } from "../inspector/TechnicalInspector";
import { ReportPanel } from "../report/ReportPanel";
import { TaskTimeline } from "../tasks/TaskTimeline";
import { Count, Empty, ErrorNote, Icon, Loading, Panel, Tabs } from "../ui";
import { ClarificationCard, FollowUpCard } from "./Attention";
import { RunHeader } from "./RunHeader";
import { StageTracker } from "./StageTracker";

type Tab = "overview" | "sources" | "findings" | "report" | "inspector";
const TABS: Tab[] = ["overview", "sources", "findings", "report", "inspector"];

export function RunWorkspace({ runId, initialTab }: { runId: string; initialTab?: string }) {
  const { run, events, error, live, refresh, wake } = useRun(runId);
  const { changed } = useWorkspace();
  const [tab, setTabState] = useState<Tab>(TABS.includes(initialTab as Tab) ? (initialTab as Tab) : "overview");
  const [showInspector, setShowInspector] = useState(inspectorEnabled() || initialTab === "inspector");
  const [approvals, setApprovals] = useState<Approval[]>([]);

  const setTab = (t: Tab) => {
    setTabState(t);
    history.replaceState(null, "", `#/runs/${runId}${t === "overview" ? "" : `/${t}`}`);
  };

  const awaitingApproval = run?.phase === "awaiting_input" && run.awaiting?.type === "approval";
  useEffect(() => {
    if (!awaitingApproval) {
      setApprovals([]);
      return;
    }
    api.approvals({ run_id: runId, status: "pending" }).then(setApprovals).catch(() => setApprovals([]));
  }, [runId, awaitingApproval, events.length]);

  // Keep the sidebar's status for this run current.
  useEffect(() => {
    if (run) changed();
  }, [run?.phase]); // eslint-disable-line react-hooks/exhaustive-deps

  const views = useMemo(() => (run ? taskViews(run.tasks, events, run.phase) : []), [run, events]);
  const labels = useMemo(() => taskLabels(views), [views]);
  const taskLabel = useCallback((id: string) => labels.get(id), [labels]);
  const cited = useMemo(() => new Set(run?.report?.cited_source_ids ?? []), [run?.report]);
  const toolVersion = useMemo(() => events.filter((e) => e.type === "tool_call" || e.type === "action_executed" || e.type === "run_status").length, [events]);

  if (!run) {
    return <div className="mx-auto max-w-7xl px-4 py-8 sm:px-6">{error ? <ErrorNote message={error} /> : <Loading label="Loading research run" />}</div>;
  }

  const acted = () => {
    void refresh();
    wake();
    changed();
  };
  const active = ACTIVE_PHASES.has(run.phase);
  const wantsAction = Boolean(run.task_spec?.actions?.length);
  const verifiedCount = run.findings.filter((f) => f.verified).length;

  const tabs = [
    { key: "overview" as const, label: "Execution" },
    { key: "sources" as const, label: <>Sources<Count n={run.sources.length} /></> },
    { key: "findings" as const, label: <>Findings<Count n={verifiedCount} /></> },
    { key: "report" as const, label: <>Report{run.report && <span className="ml-1.5 inline-block h-1.5 w-1.5 rounded-full bg-ok align-middle" />}</> },
    ...(showInspector ? [{ key: "inspector" as const, label: "Technical inspector" }] : []),
  ];

  return (
    <div className="mx-auto max-w-[1400px] space-y-4 px-4 py-6 sm:px-6">
      <RunHeader run={run} onActed={acted} />

      {/* What needs the user, first. */}
      {run.phase === "awaiting_input" && run.awaiting?.type === "clarification" && (
        <ClarificationCard runId={run.id} questions={run.awaiting.questions} onAnswered={acted} />
      )}
      {approvals.length > 0 && (
        <div className="space-y-3">
          <p className="flex items-center gap-2 text-[12.5px] text-ink-2">
            <Icon name="shield" size={14} className="text-warn" />
            The run is paused. Nothing below runs until you decide; approving resumes the workflow.
          </p>
          {approvals.map((a) => (
            <ApprovalCard key={a.id} approval={a} onDecided={acted} />
          ))}
        </div>
      )}

      <div className="flex flex-wrap items-end gap-3">
        <div className="min-w-0 flex-1">
          <Tabs tabs={tabs} value={tab === "inspector" && !showInspector ? "overview" : tab} onChange={setTab} />
        </div>
        <button
          className="btn btn-ghost focus-ring py-1! text-xs"
          aria-pressed={showInspector}
          onClick={() => {
            const next = !showInspector;
            setShowInspector(next);
            if (!next && tab === "inspector") setTab("overview");
          }}
          title="Developer details: model, MCP servers, tool calls, raw events"
        >
          <Icon name="terminal" size={13} /> {showInspector ? "Hide" : "Show"} technical details
        </button>
      </div>

      {tab === "overview" && (
        <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_400px]">
          <div className="min-w-0 space-y-4">
            <Panel title="Workflow" icon="activity" hint="Each stage lights up when the backend reports it was reached. The highlighted stage is the one in progress.">
              <StageTracker events={events} phase={run.phase} wantsAction={wantsAction} />
            </Panel>
            <Panel
              title="Research plan"
              icon="layers"
              hint="The tasks the planning agent created, in order. Status comes from the backend: a task shows as Running only after the backend reports it started."
            >
              <TaskTimeline views={views} planning={active} phaseActive={active} />
            </Panel>
            {run.actions.length > 0 && (
              <Panel title="Actions" icon="shield" hint="Side-effecting steps you asked for (such as saving a file). Each needs your approval before it runs.">
                <ActionList actions={run.actions} />
              </Panel>
            )}
            {run.phase === "completed" && run.session_id && (
              <FollowUpCard
                sessionId={run.session_id}
                parentRunId={run.id}
                onStarted={(id) => {
                  changed();
                  navigate({ page: "run", id });
                }}
              />
            )}
          </div>
          <Panel title="Agent activity" icon="activity" className="flex h-[min(78vh,900px)] flex-col xl:sticky xl:top-4" bodyClassName="min-h-0 flex-1">
            <ActivityFeed events={events} live={live} taskLabel={taskLabel} />
          </Panel>
        </div>
      )}

      {tab === "sources" && (
        <div className="panel overflow-hidden">
          <SourcesExplorer sources={run.sources} findings={run.findings} cited={cited} taskLabel={taskLabel} />
        </div>
      )}
      {tab === "findings" && <FindingsAnalysis findings={run.findings} coverage={run.coverage} events={events} />}
      {tab === "report" && <ReportPanel run={run} />}
      {tab === "inspector" && showInspector && <TechnicalInspector run={run} events={events} views={views} version={toolVersion} />}
      {tab === "inspector" && !showInspector && <Empty title="Technical details are hidden" />}

      {!active && TERMINAL.has(run.phase) && run.phase !== "completed" && (
        <p className="text-center text-[12px] text-ink-3">
          This run {run.phase === "failed" ? "failed" : "was cancelled"}. Findings and sources gathered before it stopped are still shown above.
        </p>
      )}
    </div>
  );
}
