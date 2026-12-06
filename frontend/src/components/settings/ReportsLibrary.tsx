import { useState } from "react";
import { downloadReport, errorText } from "../../api/client";
import type { ReportFormat } from "../../api/types";
import { useWorkspace } from "../../hooks/useWorkspace";
import { dateTime, shortId } from "../../lib/format";
import { href } from "../../lib/route";
import { runTitle } from "../../lib/runModel";
import { Empty, ErrorNote, Icon, Loading } from "../ui";

export function ReportsLibrary() {
  const { runs, runsLoading } = useWorkspace();
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const completed = runs.filter((r) => r.phase === "completed");

  const download = async (runId: string, format: ReportFormat) => {
    setBusy(`${runId}:${format}`);
    setError(null);
    try {
      await downloadReport(runId, format);
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="mx-auto max-w-5xl px-4 py-8 sm:px-6">
      <p className="eyebrow">Library</p>
      <h2 className="mt-1.5 text-[24px] font-semibold tracking-tight text-ink">Reports</h2>
      <p className="mt-1.5 text-sm text-ink-2">Every completed research run has a cited report. Open it, or export it as PDF, Markdown or HTML.</p>
      <ErrorNote message={error} className="mt-4" />
      <div className="panel mt-6 overflow-hidden">
        {runsLoading ? (
          <Loading label="Loading reports" />
        ) : completed.length ? (
          <ul className="divide-y divide-line">
            {completed.map((r) => (
              <li key={r.id} className="flex flex-wrap items-center gap-4 px-4 py-3.5">
                <Icon name="file" size={18} className="text-ink-3" />
                <a href={href({ page: "run", id: r.id, tab: "report" })} className="focus-ring min-w-0 flex-1 basis-80 rounded">
                  <p className="line-clamp-2 text-[13.5px] leading-snug font-medium text-ink hover:underline">{runTitle(r.objective, 160)}</p>
                  <p className="mt-0.5 text-[11.5px] text-ink-3">
                    {dateTime(r.finished_at ?? r.created_at)} · <span className="mono">run {shortId(r.id)}</span>
                    {r.parent_run_id && " · follow-up"}
                  </p>
                </a>
                <div className="flex gap-1.5">
                  {(["pdf", "md", "html"] as const).map((f) => (
                    <button key={f} className="btn btn-secondary focus-ring px-2.5! py-1! text-xs" disabled={busy !== null} onClick={() => void download(r.id, f)}>
                      {busy === `${r.id}:${f}` ? "…" : f === "md" ? "MD" : f.toUpperCase()}
                    </button>
                  ))}
                </div>
              </li>
            ))}
          </ul>
        ) : (
          <Empty title="No reports yet" icon="book">
            Reports appear here when research runs complete.
          </Empty>
        )}
      </div>
    </div>
  );
}
