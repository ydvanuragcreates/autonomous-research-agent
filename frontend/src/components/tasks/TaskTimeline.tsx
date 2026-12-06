import { useMemo, useState } from "react";
import { useNow } from "../../hooks/common";
import { duration, time } from "../../lib/format";
import { WORKFLOW_NODE, type TaskState, type TaskView } from "../../lib/runModel";
import { Badge, Empty, TaskStateBadge, Tooltip } from "../ui";

const RAIL: Record<TaskState, string> = {
  pending: "border-line-strong bg-surface",
  running: "border-run bg-run-soft",
  completed: "border-ok bg-ok",
  failed: "border-bad bg-bad",
  blocked: "border-warn bg-warn-soft",
};

function TaskRow({
  view,
  numberOf,
  highlight,
  onHover,
  now,
}: {
  view: TaskView;
  numberOf: (id: string) => number | undefined;
  highlight: "self" | "dependency" | "dependent" | null;
  onHover: (id: string | null) => void;
  now: number;
}) {
  const { task, state, timing } = view;
  const node = WORKFLOW_NODE[task.kind];
  const running = state === "running";
  const liveMs = running && timing.startedAt ? now - new Date(timing.startedAt).getTime() : undefined;
  const ring =
    highlight === "self"
      ? "border-accent bg-accent-soft/50"
      : highlight === "dependency"
        ? "border-signal/60 bg-surface-2"
        : highlight === "dependent"
          ? "border-line-strong bg-surface-2"
          : "border-transparent";

  return (
    <li className="relative pl-7" onMouseEnter={() => onHover(task.id)} onMouseLeave={() => onHover(null)}>
      <span className={`absolute top-4 left-[5px] z-10 h-3 w-3 rounded-full border-2 ${RAIL[state]} ${running ? "animate-ping-soft text-run" : ""}`} />
      <div className={`rounded-lg border px-3.5 py-3 transition ${ring}`} tabIndex={0} onFocus={() => onHover(task.id)} onBlur={() => onHover(null)}>
        <div className="flex flex-wrap items-start gap-x-3 gap-y-1.5">
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <span className="eyebrow">Task {view.number}</span>
              {highlight === "dependency" && <span className="text-[10.5px] text-signal">needed by hovered task</span>}
              {highlight === "dependent" && <span className="text-[10.5px] text-ink-3">waits on hovered task</span>}
            </div>
            <p className="mt-0.5 text-[13.5px] leading-snug font-medium text-ink">{task.title}</p>
            {task.question && task.question !== task.title && <p className="mt-1 text-[12.5px] leading-relaxed text-ink-2">{task.question}</p>}
          </div>
          <TaskStateBadge state={state} />
        </div>

        <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
          <Tooltip content={node.description}>
            <span tabIndex={0} className="focus-ring">
              <Badge tone="info">{node.name} node</Badge>
            </span>
          </Tooltip>
          {task.entity && <Badge>{task.entity}</Badge>}
          {task.attribute && <Badge>{task.attribute}</Badge>}
          {task.evidence === "pages" && <Badge tone="good">read full pages</Badge>}
          {task.evidence === "snippets_only" && (
            <Badge tone="warn" title="Only search-result snippets were seen; no page was read in full.">
              snippets only
            </Badge>
          )}
          {task.attempts > 1 && <Badge tone="warn">attempt {task.attempts}</Badge>}
          {task.depends_on.map((dep) => (
            <Badge key={dep} title={`Starts after ${dep}`}>
              ← after Task {numberOf(dep) ?? dep}
            </Badge>
          ))}
        </div>

        {(timing.startedAt || timing.finishedAt) && (
          <div className="mono mt-2.5 flex flex-wrap gap-x-4 gap-y-0.5 text-[11px] text-ink-3 tnum">
            {timing.startedAt && <span>started {time(timing.startedAt)}</span>}
            {timing.finishedAt && <span>finished {time(timing.finishedAt)}</span>}
            {view.durationMs !== undefined && <span>took {duration(view.durationMs)}</span>}
            {liveMs !== undefined && <span className="text-run">running for {duration(liveMs)}</span>}
          </div>
        )}
        {task.error && <p className="mt-2 text-[12px] text-bad">{task.error}</p>}
      </div>
    </li>
  );
}

export function TaskTimeline({ views, planning, phaseActive }: { views: TaskView[]; planning: boolean; phaseActive: boolean }) {
  const [hovered, setHovered] = useState<string | null>(null);
  const now = useNow(phaseActive && views.some((v) => v.state === "running"));
  const byId = useMemo(() => new Map(views.map((v) => [v.task.id, v])), [views]);
  const rounds = useMemo(() => [...new Set(views.map((v) => v.task.round))].sort((a, b) => a - b), [views]);

  if (!views.length) {
    return planning ? (
      <Empty title="Planning the research" icon="layers">
        The plan appears here as soon as the planning agent creates it.
      </Empty>
    ) : (
      <Empty title="No research tasks" icon="layers">
        This run had no plan (for example, a follow-up answered from earlier findings).
      </Empty>
    );
  }

  const hoveredTask = hovered ? byId.get(hovered)?.task : undefined;
  const relation = (id: string): "self" | "dependency" | "dependent" | null => {
    if (!hoveredTask) return null;
    if (id === hoveredTask.id) return "self";
    if (hoveredTask.depends_on.includes(id)) return "dependency";
    if (byId.get(id)?.task.depends_on.includes(hoveredTask.id)) return "dependent";
    return null;
  };
  const numberOf = (id: string) => byId.get(id)?.number;

  return (
    <div className="space-y-6">
      {rounds.map((round) => {
        const inRound = views.filter((v) => v.task.round === round);
        const done = inRound.filter((v) => v.state === "completed").length;
        return (
          <section key={round}>
            <div className="mb-2 flex items-center gap-2">
              <h3 className="eyebrow">Round {round || 1}</h3>
              <span className="h-px flex-1 bg-line" />
              <span className="text-[11px] text-ink-3 tnum">
                {done}/{inRound.length} completed
              </span>
            </div>
            <ol className="relative space-y-2 before:absolute before:top-2 before:bottom-2 before:left-[10px] before:w-px before:bg-line">
              {inRound.map((v) => (
                <TaskRow key={v.task.id} view={v} numberOf={numberOf} highlight={relation(v.task.id)} onHover={setHovered} now={now} />
              ))}
            </ol>
          </section>
        );
      })}
      <p className="text-[11.5px] text-ink-3">Hover a task to highlight the tasks it waits for and the tasks that wait for it.</p>
    </div>
  );
}
