import { useMemo, useState } from "react";
import type { Finding, Source, SourceType } from "../../api/types";
import { hostname, plural, safeHref } from "../../lib/format";
import { GLOSSARY } from "../../lib/glossary";
import { Badge, Empty, ExternalLink, Icon, InfoTip } from "../ui";

const TYPE: Record<SourceType, { label: string; help: string }> = {
  primary: { label: "Primary", help: "Official site, regulator, filing, or the project's own repository." },
  reference: { label: "Reference", help: "Encyclopaedia, standards body or academic source." },
  secondary: { label: "Secondary", help: "Press, analysts or documentation aggregators." },
  community: { label: "Community", help: "Blogs, forums and listicles." },
  unknown: { label: "Unclassified", help: "The site's type could not be determined." },
};

function Reliability({ score }: { score: number }) {
  const pct = Math.round(score * 100);
  const color = pct >= 75 ? "bg-ok" : pct >= 50 ? "bg-signal" : "bg-warn";
  return (
    <div className="flex items-center gap-2" title={`Reliability ${pct}/100`}>
      <div className="h-1 w-14 overflow-hidden rounded-full bg-surface-3">
        <div className={`h-full rounded-full ${color}`} style={{ width: `${pct}%` }} />
      </div>
      <span className="mono text-[11px] text-ink-3 tnum">{pct}</span>
    </div>
  );
}

function SourceRow({ source, findings, cited, taskLabel }: { source: Source; findings: Finding[]; cited: boolean; taskLabel: (id: string) => string | undefined }) {
  const [open, setOpen] = useState(false);
  const verified = findings.filter((f) => f.verified);
  const href = safeHref(source.url);
  return (
    <li className="border-b border-line last:border-0">
      <div className="flex flex-wrap items-start gap-x-4 gap-y-2 px-4 py-3">
        <button
          className="focus-ring mt-0.5 rounded text-ink-3 hover:text-ink disabled:opacity-30"
          aria-label={open ? "Hide evidence" : "Show evidence"}
          aria-expanded={open}
          disabled={!findings.length}
          onClick={() => setOpen(!open)}
        >
          <Icon name={open ? "chevronDown" : "chevronRight"} size={15} />
        </button>
        <div className="min-w-0 flex-1 basis-72">
          <p className="truncate text-[13.5px] font-medium text-ink">{source.title || hostname(source.url)}</p>
          <div className="mt-0.5 flex min-w-0 items-center gap-2 text-[12px]">
            <span className="shrink-0 text-ink-2">{hostname(source.url)}</span>
            <ExternalLink href={href} className="mono min-w-0 truncate text-[11px] text-accent-ink">
              <span className="truncate">{source.url}</span>
            </ExternalLink>
          </div>
          {source.task_ids.length > 0 && (
            <p className="mt-1 truncate text-[11.5px] text-ink-3">Found by {source.task_ids.map((id) => taskLabel(id) ?? id).join(", ")}</p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge title={TYPE[source.source_type].help}>{TYPE[source.source_type].label}</Badge>
          <Badge tone={source.kind === "page" ? "info" : "muted"} title={source.kind === "page" ? "The page was fetched and read in full." : "Seen only as a search result snippet."}>
            {source.kind === "page" ? "Read in full" : "Search result"}
          </Badge>
          {cited && <Badge tone="good">Cited in report</Badge>}
        </div>
        <div className="w-28 shrink-0">
          <Reliability score={source.score} />
        </div>
        <div className="w-32 shrink-0 text-right text-[12px]">
          {verified.length ? (
            <span className="text-ok">{plural(verified.length, "verified fact")}</span>
          ) : findings.length ? (
            <span className="text-warn">{plural(findings.length, "unverified fact")}</span>
          ) : (
            <span className="text-ink-3">no facts extracted</span>
          )}
        </div>
      </div>
      {open && (
        <ul className="space-y-2 border-t border-line bg-surface-2/50 px-4 py-3 pl-11">
          {findings.map((f) => (
            <li key={f.id} className="text-[12.5px]">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-ink">
                  {f.subject} · {f.attribute}: <span className="font-medium text-accent-ink">{f.value}</span>
                </span>
                {f.verified ? <Badge tone="good">verified</Badge> : <Badge tone="warn">unverified</Badge>}
              </div>
              <blockquote className="mt-1 border-l-2 border-line-strong pl-2.5 text-[12px] leading-relaxed text-ink-2">“{f.quote}”</blockquote>
            </li>
          ))}
        </ul>
      )}
    </li>
  );
}

export function SourcesExplorer({
  sources,
  findings,
  cited,
  taskLabel,
}: {
  sources: Source[];
  findings: Finding[];
  cited: Set<string>;
  taskLabel: (id: string) => string | undefined;
}) {
  const [query, setQuery] = useState("");
  const [type, setType] = useState<SourceType | "all">("all");
  const [onlyEvidence, setOnlyEvidence] = useState(false);

  const bySource = useMemo(() => {
    const m = new Map<string, Finding[]>();
    for (const f of findings) m.set(f.source_id, [...(m.get(f.source_id) ?? []), f]);
    return m;
  }, [findings]);

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return sources
      .filter((s) => type === "all" || s.source_type === type)
      .filter((s) => !onlyEvidence || (bySource.get(s.id) ?? []).some((f) => f.verified))
      .filter((s) => !q || `${s.title ?? ""} ${s.url}`.toLowerCase().includes(q))
      .sort(
        (a, b) =>
          Number(cited.has(b.id)) - Number(cited.has(a.id)) ||
          (bySource.get(b.id)?.filter((f) => f.verified).length ?? 0) - (bySource.get(a.id)?.filter((f) => f.verified).length ?? 0) ||
          b.score - a.score,
      );
  }, [sources, type, onlyEvidence, query, bySource, cited]);

  if (!sources.length) {
    return (
      <Empty title="No sources yet" icon="link">
        Sources appear as research tasks search and read the web.
      </Empty>
    );
  }

  const types = [...new Set(sources.map((s) => s.source_type))];
  return (
    <div>
      <div className="flex flex-wrap items-center gap-3 border-b border-line px-4 py-3">
        <label className="relative min-w-48 flex-1">
          <span className="sr-only">Filter sources</span>
          <Icon name="search" size={14} className="pointer-events-none absolute top-1/2 left-2.5 -translate-y-1/2 text-ink-3" />
          <input className="input py-1.5! pl-8!" placeholder="Filter by title or URL" value={query} onChange={(e) => setQuery(e.target.value)} />
        </label>
        <select className="input w-auto! py-1.5!" value={type} onChange={(e) => setType(e.target.value as SourceType | "all")} aria-label="Source type">
          <option value="all">All types</option>
          {types.map((t) => (
            <option key={t} value={t}>
              {TYPE[t].label}
            </option>
          ))}
        </select>
        <label className="flex items-center gap-2 text-[12.5px] text-ink-2">
          <input type="checkbox" className="accent-[var(--accent)]" checked={onlyEvidence} onChange={(e) => setOnlyEvidence(e.target.checked)} />
          Supports verified facts
        </label>
      </div>
      <div className="flex items-center gap-4 border-b border-line px-4 py-1.5 pl-11 text-[11px] text-ink-3">
        <span className="flex-1">
          {shown.length} of {plural(sources.length, "source")}
        </span>
        <span className="flex w-28 items-center gap-1">
          Reliability <InfoTip text={GLOSSARY.reliability} />
        </span>
        <span className="w-32 text-right">Evidence</span>
      </div>
      <ul>
        {shown.map((s) => (
          <SourceRow key={s.id} source={s} findings={bySource.get(s.id) ?? []} cited={cited.has(s.id)} taskLabel={taskLabel} />
        ))}
      </ul>
      <p className="border-t border-line px-4 py-2.5 text-[11.5px] text-ink-3">
        Publication dates, retrieval times and relevance scores are not recorded by the research tools yet, so they are not shown.
      </p>
    </div>
  );
}
