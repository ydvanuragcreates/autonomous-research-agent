import { useEffect, useMemo, useState } from "react";
import { api, errorText } from "../../api/client";
import type { ModelProfile, RunOptions } from "../../api/types";
import { useLoad } from "../../hooks/common";
import { useWorkspace } from "../../hooks/useWorkspace";
import { relative } from "../../lib/format";
import { href, navigate } from "../../lib/route";
import { runTitle } from "../../lib/runModel";
import { ErrorNote, Icon, InfoTip, PhaseBadge } from "../ui";

// Depth presets set existing run limits; the backend has no notion of a "mode". What each sets is shown.
const DEPTHS = [
  { key: "quick", name: "Quick scan", options: { max_rounds: 1, max_tool_calls: 15, max_parallel_tasks: 3 }, blurb: "One pass. Good for a fast overview." },
  { key: "standard", name: "Standard", options: { max_rounds: 2, max_tool_calls: 40, max_parallel_tasks: 3 }, blurb: "Researches, checks for gaps, fills them once." },
  { key: "deep", name: "Deep investigation", options: { max_rounds: 3, max_tool_calls: 80, max_parallel_tasks: 4 }, blurb: "More rounds and sources. Slower, more thorough." },
] as const;

type DepthKey = (typeof DEPTHS)[number]["key"] | "custom";

const EXAMPLES = [
  "Compare the pricing, free-tier limits and data-residency options of Supabase, Firebase and Appwrite for a small EU startup.",
  "Identify the licences of the three most widely used open-source vector databases and explain what each licence allows for commercial use.",
  "Compare PostgreSQL and MySQL replication options (types, failover, consistency) and save the report to reports/replication.md",
];

const TIPS = [
  ["Name the subjects", "which products, companies or topics"],
  ["Say what to compare", "price, licence, limits, performance…"],
  ["Give the context", "who it is for, region, constraints"],
  ["Ask for an action if you want one", "e.g. “save the report to reports/x.md” (needs your approval)"],
] as const;

function engineOf(m: ModelProfile): { tag: string; note: string } {
  return m.provider === "ollama"
    ? { tag: "Local", note: "Runs on this machine · private · no cost" }
    : { tag: "Hosted", note: `${m.provider} API · higher quality · billed per use` };
}

function ModelChooser({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  const models = useLoad(() => api.models(), "models");
  const list = models.data ?? [];
  if (models.error) return <ErrorNote message={`Could not load models: ${models.error}`} />;
  return (
    <div className="grid gap-2 sm:grid-cols-2" role="radiogroup" aria-label="Model">
      {list.map((m) => {
        const selected = value ? value === m.name : m.is_default;
        const e = engineOf(m);
        return (
          <button
            key={m.name}
            type="button"
            role="radio"
            aria-checked={selected}
            disabled={!m.available}
            onClick={() => onChange(m.is_default ? "" : m.name)}
            className={`focus-ring rounded-lg border px-3 py-2.5 text-left transition disabled:cursor-not-allowed disabled:opacity-45 ${
              selected ? "border-accent bg-accent-soft" : "border-line hover:border-line-strong hover:bg-surface-2"
            }`}
          >
            <div className="flex items-center gap-2">
              <span className="text-[13px] font-medium text-ink">{m.name}</span>
              <span className="rounded bg-surface-3 px-1.5 py-px text-[10.5px] text-ink-2">{e.tag}</span>
              {m.is_default && <span className="text-[10.5px] text-ink-3">default</span>}
            </div>
            <div className="mono mt-0.5 truncate text-[11.5px] text-ink-3">{m.model}</div>
            <div className="mt-1 text-[11.5px] text-ink-3">{m.available ? e.note : "Unavailable: provider not configured"}</div>
          </button>
        );
      })}
      {!list.length && !models.error && <p className="text-xs text-ink-3">Loading models…</p>}
    </div>
  );
}

function NumberField({ label, value, onChange, min, max, step = 1, placeholder }: { label: string; value: number | undefined; onChange: (v: number | undefined) => void; min: number; max: number; step?: number; placeholder?: string }) {
  return (
    <label className="block">
      <span className="field-label">{label}</span>
      <input
        type="number"
        className="input tnum"
        min={min}
        max={max}
        step={step}
        placeholder={placeholder}
        value={value ?? ""}
        onChange={(e) => onChange(e.target.value === "" ? undefined : Number(e.target.value))}
      />
    </label>
  );
}

export function ResearchHome() {
  const { runs, changed } = useWorkspace();
  const [objective, setObjective] = useState("");
  const [profile, setProfile] = useState("");
  const [depth, setDepth] = useState<DepthKey>("standard");
  const [options, setOptions] = useState<RunOptions>({ ...DEPTHS[1].options, allow_clarification: true });
  const [advanced, setAdvanced] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const preset = DEPTHS.find((d) => d.key === depth);
    if (preset) setOptions((o) => ({ ...o, ...preset.options }));
  }, [depth]);

  const set = (patch: Partial<RunOptions>) => {
    setOptions((o) => ({ ...o, ...patch }));
    setDepth("custom");
  };

  const submit = async () => {
    if (!objective.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      const run = await api.startRun(objective.trim(), profile || null, options);
      changed();
      navigate({ page: "run", id: run.id });
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(false);
    }
  };

  const words = objective.trim() ? objective.trim().split(/\s+/).length : 0;
  const recent = runs.slice(0, 5);
  const reports = useMemo(() => runs.filter((r) => r.phase === "completed").slice(0, 4), [runs]);

  return (
    <div className="mx-auto max-w-6xl px-4 py-8 sm:px-8">
      <div className="mb-6">
        <p className="eyebrow">New investigation</p>
        <h2 className="mt-1.5 text-[26px] font-semibold tracking-tight text-ink">What should the agent find out?</h2>
        <p className="mt-1.5 max-w-2xl text-sm leading-relaxed text-ink-2">
          Describe the research objective in detail. The agent plans the work, searches and reads sources, verifies every fact against
          its source, and writes a cited report. Anything that changes data waits for your approval.
        </p>
      </div>

      <div className="grid gap-6 xl:grid-cols-[minmax(0,1fr)_300px]">
        <div className="space-y-5">
          <div className="panel overflow-hidden">
            <label htmlFor="objective" className="sr-only">
              Research objective
            </label>
            <textarea
              id="objective"
              className="block min-h-44 w-full resize-y bg-transparent px-5 py-4 text-[15px] leading-relaxed text-ink outline-none placeholder:text-ink-3"
              placeholder="e.g. Compare the pricing, limits and data-residency options of three managed Postgres providers for a European SaaS with 50k users…"
              value={objective}
              maxLength={8000}
              onChange={(e) => setObjective(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) void submit();
              }}
            />
            <div className="flex flex-wrap items-center gap-3 border-t border-line bg-surface-2/60 px-4 py-2.5">
              <span className="text-[11.5px] text-ink-3 tnum">
                {words} {words === 1 ? "word" : "words"}
                {words > 0 && words < 8 && <span className="text-warn"> · add detail for better results</span>}
              </span>
              <span className="hidden text-[11.5px] text-ink-3 sm:inline">Ctrl + Enter to start</span>
              <div className="ml-auto flex items-center gap-3">
                <ErrorNote message={error} className="py-1! text-xs!" />
                <button className="btn btn-primary focus-ring px-4!" disabled={busy || !objective.trim()} onClick={() => void submit()}>
                  {busy ? "Starting…" : "Start research"}
                  <Icon name="chevronRight" size={15} />
                </button>
              </div>
            </div>
          </div>

          <div>
            <div className="mb-2 flex items-center gap-1.5">
              <h3 className="eyebrow">Research depth</h3>
              <InfoTip text="Each preset sets the run's limits: how many research rounds, how many tool uses (searches, page reads) and how many tasks run at once. You can fine-tune them under Advanced." />
            </div>
            <div className="grid gap-2 sm:grid-cols-3" role="radiogroup" aria-label="Research depth">
              {DEPTHS.map((d) => (
                <button
                  key={d.key}
                  type="button"
                  role="radio"
                  aria-checked={depth === d.key}
                  onClick={() => setDepth(d.key)}
                  className={`focus-ring rounded-lg border px-3 py-2.5 text-left transition ${
                    depth === d.key ? "border-accent bg-accent-soft" : "border-line bg-surface hover:border-line-strong"
                  }`}
                >
                  <div className="text-[13px] font-medium text-ink">{d.name}</div>
                  <div className="mt-0.5 text-[11.5px] leading-snug text-ink-3">{d.blurb}</div>
                  <div className="mono mt-1.5 text-[10.5px] text-ink-3">
                    {d.options.max_rounds} {d.options.max_rounds === 1 ? "round" : "rounds"} · {d.options.max_tool_calls} tool uses · {d.options.max_parallel_tasks} parallel
                  </div>
                </button>
              ))}
            </div>
            {depth === "custom" && <p className="mt-1.5 text-[11.5px] text-ink-3">Custom limits (set under Advanced).</p>}
          </div>

          <div>
            <h3 className="eyebrow mb-2">Model</h3>
            <ModelChooser value={profile} onChange={setProfile} />
          </div>

          <div className="panel">
            <button
              type="button"
              className="focus-ring flex w-full items-center gap-2 px-4 py-3 text-left text-[13px] font-medium text-ink-2 hover:text-ink"
              aria-expanded={advanced}
              onClick={() => setAdvanced(!advanced)}
            >
              <Icon name={advanced ? "chevronDown" : "chevronRight"} size={15} />
              Advanced limits
              <span className="ml-auto text-[11.5px] font-normal text-ink-3">
                {options.max_cost_usd !== undefined ? `cost cap $${options.max_cost_usd}` : "server default cost cap"}
                {options.allow_clarification ? " · may ask a question first" : ""}
              </span>
            </button>
            {advanced && (
              <div className="grid grid-cols-2 gap-4 border-t border-line px-4 py-4 md:grid-cols-4">
                <NumberField label="Research rounds" min={1} max={5} value={options.max_rounds} onChange={(v) => set({ max_rounds: v })} />
                <NumberField label="Tool uses (max)" min={1} max={200} value={options.max_tool_calls} onChange={(v) => set({ max_tool_calls: v })} />
                <NumberField label="Parallel tasks" min={1} max={8} value={options.max_parallel_tasks} onChange={(v) => set({ max_parallel_tasks: v })} />
                <NumberField label="Cost cap (USD)" min={0} max={50} step={0.1} placeholder="server default" value={options.max_cost_usd} onChange={(v) => set({ max_cost_usd: v })} />
                <label className="col-span-2 flex items-start gap-2.5 text-[13px] text-ink-2 md:col-span-4">
                  <input
                    type="checkbox"
                    className="mt-0.5 accent-[var(--accent)]"
                    checked={options.allow_clarification ?? false}
                    onChange={(e) => setOptions({ ...options, allow_clarification: e.target.checked })}
                  />
                  <span>
                    Let the agent ask a clarifying question first
                    <span className="block text-[11.5px] text-ink-3">Only when the objective is ambiguous. The run pauses until you answer.</span>
                  </span>
                </label>
              </div>
            )}
          </div>

          <div>
            <h3 className="eyebrow mb-2">Example objectives</h3>
            <div className="grid gap-2 md:grid-cols-3">
              {EXAMPLES.map((ex) => (
                <button
                  key={ex}
                  type="button"
                  className="focus-ring rounded-lg border border-dashed border-line-strong px-3 py-2.5 text-left text-[12.5px] leading-snug text-ink-2 transition hover:border-accent hover:text-ink"
                  onClick={() => setObjective(ex)}
                >
                  {ex}
                </button>
              ))}
            </div>
          </div>
        </div>

        <aside className="space-y-5">
          <div className="panel p-4">
            <h3 className="eyebrow mb-3">A strong objective</h3>
            <ul className="space-y-2.5">
              {TIPS.map(([head, rest]) => (
                <li key={head} className="flex gap-2.5 text-[12.5px] leading-snug">
                  <Icon name="check" size={14} className="mt-0.5 text-accent" />
                  <span>
                    <span className="text-ink">{head}</span> <span className="text-ink-3">— {rest}</span>
                  </span>
                </li>
              ))}
            </ul>
          </div>

          <div className="panel">
            <header className="panel-head">
              <h3 className="text-[13px] font-semibold text-ink">Recent research</h3>
            </header>
            {recent.length ? (
              <ul className="divide-y divide-line">
                {recent.map((r) => (
                  <li key={r.id}>
                    <a href={href({ page: "run", id: r.id })} className="focus-ring block px-4 py-2.5 transition hover:bg-surface-2">
                      <p className="line-clamp-2 text-[12.5px] leading-snug text-ink">{runTitle(r.objective)}</p>
                      <div className="mt-1.5 flex items-center gap-2">
                        <PhaseBadge phase={r.phase} />
                        <span className="text-[11px] text-ink-3">{relative(r.created_at)}</span>
                      </div>
                    </a>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="px-4 py-5 text-xs text-ink-3">Your research runs will appear here.</p>
            )}
          </div>

          <div className="panel">
            <header className="panel-head">
              <h3 className="text-[13px] font-semibold text-ink">Recent reports</h3>
              <a href={href({ page: "reports" })} className="ml-auto text-[11.5px] text-accent-ink hover:underline">
                All reports
              </a>
            </header>
            {reports.length ? (
              <ul className="divide-y divide-line">
                {reports.map((r) => (
                  <li key={r.id}>
                    <a href={href({ page: "run", id: r.id, tab: "report" })} className="focus-ring flex gap-2.5 px-4 py-2.5 transition hover:bg-surface-2">
                      <Icon name="file" size={15} className="mt-0.5 text-ink-3" />
                      <span className="min-w-0">
                        <span className="line-clamp-2 text-[12.5px] leading-snug text-ink">{runTitle(r.objective)}</span>
                        <span className="text-[11px] text-ink-3">{relative(r.finished_at ?? r.created_at)}</span>
                      </span>
                    </a>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="px-4 py-5 text-xs text-ink-3">Completed research reports will appear here.</p>
            )}
          </div>
        </aside>
      </div>
    </div>
  );
}
