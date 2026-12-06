import { useMemo, useState, type ReactNode } from "react";
import type { Coverage, CoverageCell, Finding, RunEvent } from "../../api/types";
import { hostname, percent, safeHref } from "../../lib/format";
import { GLOSSARY } from "../../lib/glossary";
import { Badge, Empty, ExternalLink, Icon, InfoTip, Panel } from "../ui";

const CELL: Record<CoverageCell["status"], { cls: string; label: string }> = {
  covered: { cls: "bg-ok-soft text-ink", label: "Verified from a strong source" },
  weak: { cls: "bg-warn-soft text-ink", label: "Verified, weaker sources only" },
  conflict: { cls: "bg-bad-soft text-ink", label: "Sources disagree" },
  missing: { cls: "text-ink-3", label: "Nothing verified" },
};

function Stat({ label, value, hint, tone }: { label: string; value: ReactNode; hint: string; tone?: string }) {
  return (
    <div className="panel px-4 py-3">
      <div className="flex items-center gap-1 text-[11.5px] text-ink-3">
        {label} <InfoTip text={hint} />
      </div>
      <div className={`mt-0.5 text-[20px] font-semibold tracking-tight tnum ${tone ?? "text-ink"}`}>{value}</div>
    </div>
  );
}

function ComparisonTable({ coverage }: { coverage: Coverage }) {
  const cell = (s: string, a: string) => coverage.cells.find((c) => c.subject === s && c.attribute === a);
  return (
    <div className="overflow-x-auto">
      <table className="w-full border-collapse text-[12.5px]">
        <thead>
          <tr>
            <th className="sticky left-0 bg-surface" />
            {coverage.attributes.map((a) => (
              <th key={a} className="border-b border-line px-3 py-2 text-left text-[11px] font-medium tracking-wide text-ink-3 uppercase">
                {a}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {coverage.subjects.map((s) => (
            <tr key={s}>
              <th className="sticky left-0 border-b border-line bg-surface px-3 py-2 text-left font-medium whitespace-nowrap text-ink">{s}</th>
              {coverage.attributes.map((a) => {
                const c = cell(s, a);
                const style = c ? CELL[c.status] : CELL.missing;
                return (
                  <td key={a} className={`border-b border-line px-3 py-2 align-top ${style.cls}`} title={style.label}>
                    {c?.values.length ? c.values.join(" / ") : "—"}
                    {c?.status === "conflict" && <span className="ml-1.5 text-[10px] font-medium text-bad uppercase">conflict</span>}
                    {c && c.unverified > 0 && <span className="ml-1.5 text-[10px] text-ink-3">+{c.unverified} unverified</span>}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
      <div className="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-ink-3">
        {(Object.keys(CELL) as CoverageCell["status"][]).map((k) => (
          <span key={k} className="inline-flex items-center gap-1.5">
            <span className={`h-2.5 w-2.5 rounded-sm border border-line ${CELL[k].cls}`} /> {CELL[k].label}
          </span>
        ))}
      </div>
    </div>
  );
}

function FactItem({ f }: { f: Finding }) {
  const href = safeHref(f.url);
  return (
    <li className="py-3">
      <div className="flex flex-wrap items-start gap-2">
        <p className="min-w-0 flex-1 text-[13px] text-ink">
          <span className="text-ink-2">{f.attribute}:</span> <span className="font-medium">{f.value}</span>
        </p>
        {f.verified ? (
          <Badge tone="good" title={GLOSSARY.verified}>
            <Icon name="check" size={11} /> verified
          </Badge>
        ) : (
          <Badge tone="warn" title={GLOSSARY.unverified}>
            unverified{!f.quote_verified ? " · quote not found on page" : !f.value_grounded ? " · value not in quote" : ""}
          </Badge>
        )}
      </div>
      {f.claim && f.claim !== f.value && <p className="mt-1 text-[12.5px] text-ink-2">{f.claim}</p>}
      <blockquote className="mt-1.5 border-l-2 border-line-strong pl-2.5 text-[12px] leading-relaxed text-ink-2">“{f.quote}”</blockquote>
      <div className="mt-1.5 flex flex-wrap items-center gap-x-3 text-[11px] text-ink-3">
        <ExternalLink href={href} className="text-accent-ink">
          {hostname(f.url)}
        </ExternalLink>
        <span title="How closely the quote matches the page text">quote match {Math.round(f.quote_score)}%</span>
        {f.reason && !f.verified && <span>{f.reason}</span>}
      </div>
    </li>
  );
}

export function FindingsAnalysis({ findings, coverage, events }: { findings: Finding[]; coverage: Coverage | null; events: RunEvent[] }) {
  const [showUnverified, setShowUnverified] = useState(false);
  const verified = findings.filter((f) => f.verified);
  const conflicts = coverage?.cells.filter((c) => c.status === "conflict") ?? [];
  const missing = coverage?.cells.filter((c) => c.status === "missing") ?? [];
  const lastEval = [...events].reverse().find((e) => e.type === "evaluation");
  const evalGaps = Array.isArray(lastEval?.data.gaps) ? (lastEval.data.gaps as unknown[]).map(String) : [];

  const bySubject = useMemo(() => {
    const shown = showUnverified ? findings : verified;
    const m = new Map<string, Finding[]>();
    for (const f of shown) m.set(f.subject, [...(m.get(f.subject) ?? []), f]);
    return [...m.entries()];
  }, [findings, verified, showUnverified]);

  if (!findings.length && !coverage) {
    return (
      <Empty title="No findings yet" icon="search">
        Facts appear here as pages are read. Each is checked against the page it came from.
      </Empty>
    );
  }

  const coverageRatio = coverage?.cells.length ? coverage.cells.filter((c) => c.status === "covered" || c.status === "weak").length / coverage.cells.length : null;

  return (
    <div className="space-y-5">
      <div className="grid grid-cols-2 gap-3 md:grid-cols-5">
        <Stat label="Verified facts" value={verified.length} hint={GLOSSARY.verified} tone="text-ok" />
        <Stat label="Unverified" value={findings.length - verified.length} hint={GLOSSARY.unverified} tone={findings.length - verified.length ? "text-warn" : undefined} />
        <Stat label="Coverage" value={percent(coverageRatio)} hint={GLOSSARY.coverage} />
        <Stat label="Contradictions" value={conflicts.length} hint={GLOSSARY.conflicts} tone={conflicts.length ? "text-bad" : undefined} />
        <Stat label="Open gaps" value={missing.length} hint="Questions (subject × attribute) with no verified finding." />
      </div>

      <div className="flex items-start gap-2.5 rounded-lg border border-line bg-surface-2/60 px-4 py-3 text-[12.5px] leading-relaxed text-ink-2">
        <Icon name="info" size={15} className="mt-0.5 text-accent" />
        <p>
          <span className="font-medium text-ink">Facts vs interpretation.</span> Everything on this page was extracted from a source and checked
          against that source's text. The report's prose, comparisons and conclusions are written by the language model from the verified facts:
          those are the model's interpretation.
        </p>
      </div>

      {coverage && coverage.cells.length > 0 && (
        <Panel title="Comparison table" icon="layers" hint="Each cell is one question: a subject and an attribute. Values are from verified findings.">
          <ComparisonTable coverage={coverage} />
        </Panel>
      )}

      {conflicts.length > 0 && (
        <Panel title="Contradictory information" icon="alert">
          <ul className="space-y-2 text-[13px]">
            {conflicts.map((c) => (
              <li key={`${c.subject}|${c.attribute}`}>
                <span className="font-medium text-ink">
                  {c.subject} · {c.attribute}
                </span>
                <span className="text-ink-2"> — sources report: {c.values.join(" vs ")}</span>
              </li>
            ))}
          </ul>
        </Panel>
      )}

      {(missing.length > 0 || evalGaps.length > 0) && (
        <Panel title="Research gaps" icon="search">
          {missing.length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {missing.map((c) => (
                <Badge key={`${c.subject}|${c.attribute}`}>
                  {c.subject} · {c.attribute}
                </Badge>
              ))}
            </div>
          )}
          {evalGaps.length > 0 && (
            <div className={missing.length ? "mt-3" : ""}>
              <p className="mb-1 text-[11.5px] text-ink-3">From the last evaluation:</p>
              <ul className="list-disc space-y-0.5 pl-5 text-[12.5px] text-ink-2">
                {evalGaps.map((g) => (
                  <li key={g}>{g}</li>
                ))}
              </ul>
            </div>
          )}
        </Panel>
      )}

      <Panel
        title="Key facts"
        icon="check"
        actions={
          <label className="flex items-center gap-2 text-[12px] font-normal text-ink-2">
            <input type="checkbox" className="accent-[var(--accent)]" checked={showUnverified} onChange={(e) => setShowUnverified(e.target.checked)} />
            Include unverified
          </label>
        }
      >
        {bySubject.length ? (
          <div className="space-y-4">
            {bySubject.map(([subject, items]) => (
              <section key={subject}>
                <h3 className="eyebrow">{subject}</h3>
                <ul className="divide-y divide-line">
                  {items.map((f) => (
                    <FactItem key={f.id} f={f} />
                  ))}
                </ul>
              </section>
            ))}
          </div>
        ) : (
          <Empty title="No verified facts yet">Turn on “Include unverified” to see what was extracted but not confirmed.</Empty>
        )}
      </Panel>
    </div>
  );
}
