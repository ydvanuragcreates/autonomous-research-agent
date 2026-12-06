import { Fragment, useState } from "react";
import { api } from "../../api/client";
import type { RunDetail, RunEvent } from "../../api/types";
import { useLoad } from "../../hooks/common";
import { dateTime, duration, grouped, time } from "../../lib/format";
import type { TaskView } from "../../lib/runModel";
import { Badge, Dot, Empty, ErrorNote, Icon, JsonBlock, KeyValue, Loading, Panel } from "../ui";

const CALL_TONE: Record<string, "good" | "bad" | "warn" | "muted" | "info"> = {
  succeeded: "good",
  cached: "info",
  failed: "bad",
  timeout: "bad",
  rejected: "warn",
  outcome_unknown: "warn",
  started: "muted",
};

function ToolCallsTable({ runId, version }: { runId: string; version: number }) {
  const calls = useLoad(() => api.toolCalls(runId), `${runId}:${version}`);
  const [open, setOpen] = useState<string | null>(null);
  if (calls.error) return <ErrorNote message={calls.error} />;
  if (!calls.data) return <Loading label="Loading tool calls" />;
  if (!calls.data.length) return <Empty title="No tool calls yet" icon="terminal" />;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-[12.5px]">
        <thead>
          <tr className="border-b border-line text-left text-[11px] text-ink-3">
            <th className="py-2 pr-3 font-medium">Tool</th>
            <th className="pr-3 font-medium">Status</th>
            <th className="pr-3 text-right font-medium">Attempts</th>
            <th className="pr-3 text-right font-medium">Duration</th>
            <th className="text-right font-medium">Started</th>
          </tr>
        </thead>
        <tbody>
          {calls.data.map((c) => (
            <Fragment key={c.id}>
              <tr className="cursor-pointer border-b border-line hover:bg-surface-2" onClick={() => setOpen(open === c.id ? null : c.id)}>
                <td className="mono py-1.5 pr-3 text-[11.5px] text-ink">{c.tool}</td>
                <td className="pr-3">
                  <Badge tone={CALL_TONE[c.status] ?? "muted"}>{c.status}</Badge>
                </td>
                <td className="pr-3 text-right tnum">{c.attempts}</td>
                <td className="pr-3 text-right tnum">{duration(c.duration_ms)}</td>
                <td className="mono text-right text-[11px] text-ink-3">{time(c.started_at)}</td>
              </tr>
              {open === c.id && (
                <tr className="bg-surface-2/60">
                  <td colSpan={5} className="px-2 py-2 text-[11.5px] text-ink-2">
                    <div className="mono">
                      call {c.id} · arguments hash {c.args_hash.slice(0, 16)}
                    </div>
                    {c.error && <div className="mt-1 text-bad">{c.error}</div>}
                    <div className="mt-1 text-ink-3">Arguments and results are not stored in the journal (only a hash), by design.</div>
                  </td>
                </tr>
              )}
            </Fragment>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function TechnicalInspector({ run, events, views, version }: { run: RunDetail; events: RunEvent[]; views: TaskView[]; version: number }) {
  const models = useLoad(() => api.models(), "models");
  const servers = useLoad(() => api.mcpServers(), "mcp", 30000);
  const tools = useLoad(() => api.tools(), "tools");
  const audit = useLoad(() => api.audit(run.id), `${run.id}:${version}`);
  const [showEvents, setShowEvents] = useState(false);

  const model = models.data?.find((m) => (run.profile ? m.name === run.profile : m.is_default));
  const failedTasks = run.tasks.filter((t) => t.error);
  const errors = [
    ...(run.error ? [{ where: "run", message: run.error }] : []),
    ...failedTasks.map((t) => ({ where: views.find((v) => v.task.id === t.id)?.label ?? t.id, message: t.error! })),
    ...events.filter((e) => e.type === "budget_exhausted" || e.type === "recall_failed").map((e) => ({ where: e.type, message: String(e.data.reason ?? "") })),
  ];

  return (
    <div className="grid gap-4 xl:grid-cols-2">
      <Panel title="Model" icon="cpu">
        <KeyValue
          items={[
            ["Profile", <span className="mono">{run.profile ?? `${model?.name ?? "default"} (default)`}</span>],
            ["Provider", model?.provider ?? "–"],
            ["Model", <span className="mono">{model?.model ?? "–"}</span>],
            ["AI requests", grouped(run.usage.llm_calls)],
            ["Input tokens", grouped(run.usage.input_tokens)],
            ["Output tokens", grouped(run.usage.output_tokens)],
            ["Cost", `$${run.usage.cost_usd.toFixed(4)}${run.usage.cost_complete ? "" : " (lower bound)"}`],
          ]}
        />
        <p className="mt-3 text-[11.5px] leading-relaxed text-ink-3">
          Per-request metadata (latency, tokens per call, retries) is logged by the server but not exposed by the API yet, so only totals are shown.
        </p>
      </Panel>

      <Panel title="Run limits" icon="settings">
        <KeyValue items={Object.entries(run.limits).map(([k, v]) => [<span className="mono text-[12px]">{k}</span>, String(v)])} />
      </Panel>

      <Panel title="MCP servers" icon="database">
        {servers.error ? (
          <ErrorNote message={servers.error} />
        ) : !servers.data ? (
          <Loading />
        ) : (
          <ul className="space-y-2.5">
            {servers.data.map((s) => (
              <li key={s.name} className="text-[12.5px]">
                <div className="flex items-center gap-2">
                  <Dot tone={s.state === "connected" ? "good" : s.state === "disabled" ? "muted" : "bad"} />
                  <span className="font-medium text-ink">{s.name}</span>
                  <Badge>{s.state}</Badge>
                  <span className="mono text-[11px] text-ink-3">{s.transport}</span>
                  <span className="ml-auto text-[11.5px] text-ink-3">
                    {s.enabled_tool_count}/{s.tool_count} tools enabled
                  </span>
                </div>
                <div className="mt-0.5 pl-3.5 text-[11px] text-ink-3">
                  {s.protocol_version && <>protocol {s.protocol_version} · </>}
                  {s.last_refreshed_at && <>refreshed {dateTime(s.last_refreshed_at)}</>}
                  {s.last_error && <span className="text-bad"> · {s.last_error}</span>}
                </div>
              </li>
            ))}
          </ul>
        )}
      </Panel>

      <Panel title="Discovered tools" icon="terminal">
        {tools.error ? (
          <ErrorNote message={tools.error} />
        ) : !tools.data ? (
          <Loading />
        ) : (
          <ul className="max-h-64 space-y-1.5 overflow-y-auto">
            {tools.data.map((t) => (
              <li key={t.qualified_name} className="flex items-start gap-2 text-[12px]">
                <Dot tone={t.enabled && t.available ? "good" : "muted"} className="mt-1.5" />
                <div className="min-w-0 flex-1">
                  <span className="mono text-ink">{t.qualified_name}</span>
                  <span className="ml-2 text-ink-3">{t.source}</span>
                  <p className="truncate text-[11.5px] text-ink-3" title={t.description}>
                    {t.description}
                  </p>
                </div>
                <Badge tone={t.permission === "read" ? "muted" : t.permission === "write" ? "warn" : "bad"}>{t.permission}</Badge>
              </li>
            ))}
          </ul>
        )}
      </Panel>

      <Panel title="Tool calls" icon="activity" className="xl:col-span-2">
        <ToolCallsTable runId={run.id} version={version} />
      </Panel>

      <Panel title="Task IDs" icon="layers">
        {views.length ? (
          <ul className="space-y-1 text-[12px]">
            {views.map((v) => (
              <li key={v.task.id} className="flex gap-3">
                <span className="mono w-20 shrink-0 text-ink-3">{v.task.id}</span>
                <span className="text-ink-2">{v.label}</span>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-[12px] text-ink-3">No tasks.</p>
        )}
      </Panel>

      <Panel title="Errors & retries" icon="alert">
        {errors.length || views.some((v) => v.task.attempts > 1) ? (
          <ul className="space-y-1.5 text-[12px]">
            {errors.map((e, i) => (
              <li key={i}>
                <span className="text-ink-3">{e.where}:</span> <span className="text-bad">{e.message}</span>
              </li>
            ))}
            {views
              .filter((v) => v.task.attempts > 1)
              .map((v) => (
                <li key={v.task.id} className="text-ink-2">
                  {v.label}: {v.task.attempts} attempts
                </li>
              ))}
          </ul>
        ) : (
          <p className="text-[12px] text-ink-3">No errors recorded.</p>
        )}
      </Panel>

      <Panel title="Audit trail" icon="shield">
        {audit.error ? (
          <ErrorNote message={audit.error} />
        ) : !audit.data ? (
          <Loading />
        ) : audit.data.length ? (
          <ul className="max-h-72 space-y-1.5 overflow-y-auto text-[12px]">
            {audit.data.map((a, i) => (
              <li key={a.id ?? i} className="flex gap-3">
                <span className="mono shrink-0 text-[11px] text-ink-3">{time(a.ts)}</span>
                <span className="mono text-ink">{a.event}</span>
                <span className="text-ink-3">by {a.actor}</span>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-[12px] text-ink-3">No audit entries for this run.</p>
        )}
      </Panel>

      <Panel
        title={`Execution trace (${events.length} events)`}
        icon="terminal"
        actions={
          <button className="btn btn-ghost focus-ring py-1! text-xs" onClick={() => setShowEvents(!showEvents)}>
            <Icon name={showEvents ? "chevronDown" : "chevronRight"} size={13} /> {showEvents ? "Hide" : "Show"} raw events
          </button>
        }
      >
        {showEvents ? (
          <JsonBlock value={events} maxHeight="28rem" />
        ) : (
          <p className="text-[12px] text-ink-3">
            The ordered event stream for this run, as sent by the server over SSE. Each entry has a sequence number, timestamp, type and
            data.
          </p>
        )}
      </Panel>
    </div>
  );
}
