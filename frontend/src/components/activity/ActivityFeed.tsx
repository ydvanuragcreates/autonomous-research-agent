import { useMemo, useState } from "react";
import type { RunEvent } from "../../api/types";
import { describe, type ActivityEntry, type Category } from "../../lib/events";
import { time } from "../../lib/format";
import { Dot, Empty, Icon, JsonBlock } from "../ui";

type Filter = "all" | Category;

const FILTERS: { key: Filter; label: string }[] = [
  { key: "all", label: "All" },
  { key: "milestone", label: "Progress" },
  { key: "tool", label: "Tool uses" },
  { key: "attention", label: "Needs attention" },
  { key: "system", label: "System" },
];

function Entry({ e }: { e: ActivityEntry }) {
  const [open, setOpen] = useState(false);
  return (
    <li className="animate-rise group relative pl-5">
      <Dot tone={e.tone} className="absolute top-[7px] left-0" />
      <div className="flex items-baseline gap-2">
        <span className="mono shrink-0 text-[10.5px] text-ink-3 tnum">{time(e.ts)}</span>
        <span className="truncate text-[10.5px] font-medium tracking-wide text-ink-3 uppercase">{e.actor}</span>
      </div>
      <p className="mt-0.5 text-[13px] leading-snug text-ink">{e.title}</p>
      {e.detail && <p className="mt-0.5 text-[12px] leading-snug break-words text-ink-2">{e.detail}</p>}
      <button
        className="focus-ring mt-1 inline-flex items-center gap-1 rounded text-[11px] text-ink-3 opacity-70 transition group-hover:opacity-100 hover:text-ink-2"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
      >
        <Icon name={open ? "chevronDown" : "chevronRight"} size={12} /> Technical details
      </button>
      {open && (
        <div className="mt-1.5 space-y-1.5">
          <div className="mono flex flex-wrap gap-x-3 text-[10.5px] text-ink-3">
            <span>type: {e.type}</span>
            <span>seq: {e.seq}</span>
            {e.taskId && <span>task: {e.taskId}</span>}
            <span>{e.ts}</span>
          </div>
          <JsonBlock value={e.data} maxHeight="12rem" />
        </div>
      )}
    </li>
  );
}

export function ActivityFeed({ events, live, taskLabel }: { events: RunEvent[]; live: boolean; taskLabel: (id: string) => string | undefined }) {
  const [filter, setFilter] = useState<Filter>("all");
  const entries = useMemo(() => events.map((e) => describe(e, { taskLabel })).reverse(), [events, taskLabel]);
  const shown = filter === "all" ? entries : entries.filter((e) => e.category === filter);
  const counts = useMemo(() => {
    const c: Record<string, number> = {};
    for (const e of entries) c[e.category] = (c[e.category] ?? 0) + 1;
    return c;
  }, [entries]);

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex flex-wrap items-center gap-1.5 border-b border-line px-4 py-2.5">
        {FILTERS.map((f) => {
          const n = f.key === "all" ? entries.length : (counts[f.key] ?? 0);
          return (
            <button
              key={f.key}
              aria-pressed={filter === f.key}
              onClick={() => setFilter(f.key)}
              className={`focus-ring rounded-full px-2.5 py-0.5 text-[11.5px] transition ${
                filter === f.key ? "bg-surface-3 text-ink" : "text-ink-3 hover:text-ink-2"
              }`}
            >
              {f.label} <span className="tnum opacity-70">{n}</span>
            </button>
          );
        })}
        {live && (
          <span className="ml-auto inline-flex items-center gap-1.5 text-[11px] text-run">
            <Dot tone="run" pulse /> live
          </span>
        )}
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto px-4 py-3">
        {shown.length ? (
          <ol className="space-y-3.5">
            {shown.map((e) => (
              <Entry key={e.seq} e={e} />
            ))}
          </ol>
        ) : (
          <Empty title={entries.length ? "Nothing in this filter" : "Waiting for activity"} icon="activity">
            {entries.length ? "Choose another filter to see more." : "Events appear here as the agent works, in real time."}
          </Empty>
        )}
      </div>
    </div>
  );
}
