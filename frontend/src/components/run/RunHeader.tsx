import { useState, type ReactNode } from "react";
import { api, errorText } from "../../api/client";
import { TERMINAL, type RunDetail } from "../../api/types";
import { useNow } from "../../hooks/common";
import { compact, cost, dateTime, duration, grouped, shortId } from "../../lib/format";
import { GLOSSARY } from "../../lib/glossary";
import { href } from "../../lib/route";
import { elapsedMs, stopReasonText } from "../../lib/runModel";
import { ErrorNote, Icon, InfoTip, PhaseBadge } from "../ui";

function CopyId({ id }: { id: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      className="focus-ring mono inline-flex items-center gap-1 rounded px-1 text-[11.5px] text-ink-3 transition hover:bg-surface-2 hover:text-ink-2"
      title="Copy the full run ID"
      onClick={() => {
        void navigator.clipboard?.writeText(id).then(() => {
          setCopied(true);
          window.setTimeout(() => setCopied(false), 1200);
        });
      }}
    >
      run {shortId(id)}
      {copied && <span className="text-ok">copied</span>}
    </button>
  );
}

export function RunHeader({ run, onActed }: { run: RunDetail; onActed: () => void }) {
  const active = !TERMINAL.has(run.phase);
  const now = useNow(active);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const cancel = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.cancel(run.id);
      setConfirming(false);
      onActed();
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="panel relative overflow-hidden">
      {run.phase === "running" && <div className="running-bar absolute inset-x-0 top-0 h-px" />}
      <div className="flex flex-wrap items-start gap-4 px-5 pt-4 pb-4">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <PhaseBadge phase={run.phase} />
            <CopyId id={run.id} />
            {run.parent_run_id && (
              <a href={href({ page: "run", id: run.parent_run_id })} className="text-[11.5px] text-accent-ink hover:underline">
                ↳ follow-up of run {shortId(run.parent_run_id)}
              </a>
            )}
          </div>
          <h2 className="mt-2 text-[18px] leading-snug font-semibold tracking-tight break-words text-ink">{run.objective}</h2>
          <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-ink-3">
            <span className="inline-flex items-center gap-1.5">
              <Icon name="clock" size={13} /> Started {dateTime(run.created_at)}
            </span>
            <span className="inline-flex items-center gap-1.5 tnum">
              Elapsed <span className="mono text-ink-2">{duration(elapsedMs(run.created_at, run.finished_at, now))}</span>
              <InfoTip text={GLOSSARY.elapsed} />
            </span>
            <span className="inline-flex items-center gap-1.5">
              <Icon name="cpu" size={13} /> {run.profile ?? "default model"}
            </span>
            {run.stop_reason && <span>Stopped: {stopReasonText(run.stop_reason)}</span>}
          </div>
        </div>
        {active && (
          <div className="flex items-center gap-2">
            {confirming ? (
              <>
                <span className="text-[12px] text-ink-2">Stop this research?</span>
                <button className="btn btn-danger focus-ring" disabled={busy} onClick={() => void cancel()}>
                  {busy ? "Stopping…" : "Yes, cancel"}
                </button>
                <button className="btn btn-ghost focus-ring" onClick={() => setConfirming(false)}>
                  Keep running
                </button>
              </>
            ) : (
              <button className="btn btn-secondary focus-ring" onClick={() => setConfirming(true)}>
                <Icon name="stop" size={13} /> Cancel execution
              </button>
            )}
          </div>
        )}
      </div>
      {run.error && <ErrorNote message={run.error} className="mx-5 mb-4" />}
      <ErrorNote message={error} className="mx-5 mb-4" />
      <MetricsStrip run={run} />
    </div>
  );
}

function Metric({ label, value, sub, hint }: { label: string; value: ReactNode; sub?: ReactNode; hint: string }) {
  return (
    <div className="min-w-0 px-4 py-3">
      <div className="flex items-center gap-1 text-[11.5px] text-ink-3">
        {label}
        <InfoTip text={hint} label={`About ${label}`} />
      </div>
      <div className="mt-0.5 flex items-baseline gap-1">
        <span className="text-[17px] font-semibold tracking-tight text-ink tnum">{value}</span>
        {sub && <span className="text-[11.5px] text-ink-3 tnum">{sub}</span>}
      </div>
    </div>
  );
}

export function MetricsStrip({ run }: { run: RunDetail }) {
  const u = run.usage;
  const done = run.tasks.filter((t) => t.status === "done").length;
  return (
    <div className="grid grid-cols-2 divide-x divide-y divide-line border-t border-line bg-surface-2/40 sm:grid-cols-4 xl:grid-cols-7 xl:divide-y-0">
      <Metric label="Round" value={run.round || "–"} sub={`of ${run.limits.max_rounds}`} hint={GLOSSARY.round} />
      <Metric label="Tasks done" value={run.tasks.length ? done : "–"} sub={run.tasks.length ? `of ${run.tasks.length}` : undefined} hint={GLOSSARY.tasks} />
      <Metric label="AI requests" value={grouped(u.llm_calls)} hint={GLOSSARY.llm_calls} />
      <Metric label="Tool uses" value={grouped(u.tool_calls)} sub={`of ${run.limits.max_tool_calls}`} hint={GLOSSARY.tool_calls} />
      <Metric label="Text sent" value={compact(u.input_tokens)} sub="tokens" hint={GLOSSARY.input_tokens} />
      <Metric label="Text received" value={compact(u.output_tokens)} sub="tokens" hint={GLOSSARY.output_tokens} />
      <Metric
        label="Est. cost"
        value={cost(u.cost_usd, u.cost_complete)}
        sub={run.limits.max_cost_usd !== null ? `cap $${run.limits.max_cost_usd}` : undefined}
        hint={GLOSSARY.cost}
      />
    </div>
  );
}
