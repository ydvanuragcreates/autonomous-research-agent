import { Children, isValidElement, useMemo, useState, type ReactNode } from "react";
import Markdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { downloadReport, errorText } from "../../api/client";
import type { ReportFormat, RunDetail } from "../../api/types";
import { percent, safeHref } from "../../lib/format";
import { GLOSSARY } from "../../lib/glossary";
import { Badge, Empty, ErrorNote, Icon, InfoTip } from "../ui";

export function slug(text: string): string {
  return (
    "h-" +
    text
      .toLowerCase()
      .replace(/[^\p{L}\p{N}]+/gu, "-")
      .replace(/^-|-$/g, "")
      .slice(0, 60)
  );
}

function textOf(children: ReactNode): string {
  return Children.toArray(children)
    .map((c) => (typeof c === "string" || typeof c === "number" ? String(c) : isValidElement<{ children?: ReactNode }>(c) ? textOf(c.props.children) : ""))
    .join("");
}

/** Headings (## and ###) for the table of contents, from the Markdown source. */
export function outline(markdown: string): { level: 2 | 3; text: string; id: string }[] {
  const out: { level: 2 | 3; text: string; id: string }[] = [];
  let fenced = false;
  for (const line of markdown.split("\n")) {
    if (line.trim().startsWith("```")) fenced = !fenced;
    if (fenced) continue;
    const m = /^(##|###)\s+(.+?)\s*#*\s*$/.exec(line);
    if (m) {
      const text = m[2]!.replace(/[*_`]/g, "");
      out.push({ level: m[1] === "##" ? 2 : 3, text, id: slug(text) });
    }
  }
  return out;
}

// The report is built from web content. react-markdown never renders raw HTML (skipHtml); links are limited to
// http(s) and open without a referrer; images are not loaded (a remote image is a tracking beacon).
const components: Components = {
  a: ({ href, children }) => {
    const safe = href ? safeHref(href) : undefined;
    return safe ? (
      <a href={safe} target="_blank" rel="noopener noreferrer nofollow">
        {children}
      </a>
    ) : (
      <span>{children}</span>
    );
  },
  img: ({ alt }) => <span className="text-ink-3">[image not shown{alt ? `: ${alt}` : ""}]</span>,
  h2: ({ children }) => <h2 id={slug(textOf(children))}>{children}</h2>,
  h3: ({ children }) => <h3 id={slug(textOf(children))}>{children}</h3>,
  table: ({ children }) => (
    <div className="overflow-x-auto">
      <table>{children}</table>
    </div>
  ),
};

const FORMATS: { key: ReportFormat; label: string }[] = [
  { key: "pdf", label: "PDF" },
  { key: "md", label: "Markdown" },
  { key: "html", label: "HTML" },
];

export function ReportPanel({ run }: { run: RunDetail }) {
  const [busy, setBusy] = useState<ReportFormat | null>(null);
  const [error, setError] = useState<string | null>(null);
  const report = run.report;
  const toc = useMemo(() => (report ? outline(report.markdown) : []), [report]);

  if (!report) {
    const active = run.phase === "running" || run.phase === "queued" || run.phase === "awaiting_input";
    return (
      <Empty title={active ? "The report is not written yet" : "No report"} icon="file">
        {active
          ? "The report writer runs after research and evaluation. It will appear here automatically."
          : run.phase === "failed"
            ? "The run failed before a report was written."
            : "This run ended without a report."}
      </Empty>
    );
  }

  const m = report.metrics;
  const download = async (format: ReportFormat) => {
    setBusy(format);
    setError(null);
    try {
      await downloadReport(run.id, format);
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(null);
    }
  };

  const facts: [string, string, string][] = [
    ["Verified facts", `${m.verified_findings} of ${m.findings}`, GLOSSARY.verified],
    ["Verification rate", percent(m.verification_rate), GLOSSARY.verification_rate],
    ["Coverage", percent(m.coverage_ratio), GLOSSARY.coverage],
    ["Citations", String(m.citations), GLOSSARY.citations],
  ];
  if (m.conflicts > 0) facts.push(["Contradictions", String(m.conflicts), GLOSSARY.conflicts]);

  return (
    <div className="grid gap-6 xl:grid-cols-[minmax(0,1fr)_230px]">
      <div className="min-w-0">
        <div className="mb-4 flex flex-wrap items-center gap-x-6 gap-y-3 rounded-lg border border-line bg-surface-2/50 px-4 py-3">
          {facts.map(([label, value, hint]) => (
            <div key={label}>
              <div className="flex items-center gap-1 text-[11px] text-ink-3">
                {label} <InfoTip text={hint} />
              </div>
              <div className="text-[14px] font-semibold text-ink tnum">{value}</div>
            </div>
          ))}
          <div className="ml-auto flex flex-wrap gap-2">
            {FORMATS.map((f) => (
              <button key={f.key} className="btn btn-secondary focus-ring py-1.5!" disabled={busy !== null} onClick={() => void download(f.key)}>
                <Icon name="download" size={14} />
                {busy === f.key ? "Preparing…" : f.label}
              </button>
            ))}
          </div>
        </div>
        <ErrorNote message={error} className="mb-4" />

        {(report.is_partial || report.warnings.length > 0) && (
          <div className="mb-4 space-y-1 rounded-lg border border-warn/30 bg-warn-soft px-4 py-3 text-[13px] text-ink">
            {report.is_partial && (
              <p className="flex items-center gap-2">
                <Badge tone="warn">partial</Badge> The run stopped before its research was complete; some questions are unanswered.
              </p>
            )}
            {report.warnings.map((w) => (
              <p key={w} className="text-ink-2">
                {w}
              </p>
            ))}
          </div>
        )}

        <article className="panel px-6 py-7 sm:px-10">
          <p className="mb-6 flex items-center gap-2 border-b border-line pb-3 text-[11.5px] text-ink-3">
            <Icon name="info" size={13} />
            Written by the language model from verified findings. Every claim should carry a citation to its source.
          </p>
          <div className="report">
            <Markdown remarkPlugins={[remarkGfm]} components={components} skipHtml>
              {report.markdown}
            </Markdown>
          </div>
        </article>
      </div>

      {toc.length > 1 && (
        <nav className="hidden xl:block" aria-label="Report contents">
          <div className="sticky top-4">
            <h3 className="eyebrow mb-2">Contents</h3>
            <ul className="space-y-1 border-l border-line">
              {toc.map((h) => (
                <li key={h.id}>
                  <a
                    href={`#${h.id}`}
                    onClick={(e) => {
                      e.preventDefault();
                      document.getElementById(h.id)?.scrollIntoView({ behavior: "smooth", block: "start" });
                    }}
                    className={`-ml-px block border-l border-transparent py-0.5 text-[12px] leading-snug text-ink-3 transition hover:border-accent hover:text-ink ${h.level === 3 ? "pl-6" : "pl-3"}`}
                  >
                    {h.text}
                  </a>
                </li>
              ))}
            </ul>
          </div>
        </nav>
      )}
    </div>
  );
}
