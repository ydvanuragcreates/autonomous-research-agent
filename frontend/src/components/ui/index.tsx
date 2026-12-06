import { useId, useState, type ReactNode } from "react";
import type { Phase } from "../../api/types";
import type { Tone } from "../../lib/events";
import { PHASE_LABEL, type TaskState } from "../../lib/runModel";
import { Icon } from "./Icon";

export { Icon, type IconName } from "./Icon";

const TONE_CLASS: Record<Tone, string> = {
  info: "bg-accent-soft text-accent-ink",
  good: "bg-ok-soft text-ok",
  warn: "bg-warn-soft text-warn",
  bad: "bg-bad-soft text-bad",
  muted: "bg-idle-soft text-ink-2",
};

export const TONE_TEXT: Record<Tone, string> = {
  info: "text-accent",
  good: "text-ok",
  warn: "text-warn",
  bad: "text-bad",
  muted: "text-idle",
};

export const TONE_BG: Record<Tone, string> = {
  info: "bg-accent",
  good: "bg-ok",
  warn: "bg-warn",
  bad: "bg-bad",
  muted: "bg-idle",
};

export function Badge({ children, tone = "muted", title }: { children: ReactNode; tone?: Tone; title?: string }) {
  return (
    <span
      title={title}
      className={`inline-flex items-center gap-1 rounded-[5px] px-1.5 py-0.5 text-[11px] leading-4 font-medium whitespace-nowrap ${TONE_CLASS[tone]}`}
    >
      {children}
    </span>
  );
}

export function Dot({ tone, pulse = false, className = "" }: { tone: Tone | "run"; pulse?: boolean; className?: string }) {
  const color = tone === "run" ? "bg-run text-run" : `${TONE_BG[tone]} ${TONE_TEXT[tone]}`;
  return <span className={`inline-block h-1.5 w-1.5 shrink-0 rounded-full ${color} ${pulse ? "animate-ping-soft" : ""} ${className}`} />;
}

export const PHASE_TONE: Record<Phase, Tone | "run"> = {
  queued: "muted",
  running: "run",
  awaiting_input: "warn",
  completed: "good",
  failed: "bad",
  cancelled: "muted",
};

export function PhaseBadge({ phase }: { phase: Phase }) {
  const tone = PHASE_TONE[phase];
  const cls = tone === "run" ? "bg-run-soft text-run" : TONE_CLASS[tone];
  return (
    <span className={`inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-[11px] font-medium whitespace-nowrap ${cls}`}>
      <Dot tone={tone} pulse={phase === "running"} />
      {PHASE_LABEL[phase]}
    </span>
  );
}

export const TASK_STATE: Record<TaskState, { label: string; tone: Tone | "run"; help: string }> = {
  pending: { label: "Pending", tone: "muted", help: "Planned, not started yet. It may be waiting for the tasks it depends on." },
  running: { label: "Running", tone: "run", help: "The backend reported that this task started and has not finished." },
  completed: { label: "Completed", tone: "good", help: "Finished and produced notes and findings." },
  failed: { label: "Failed", tone: "bad", help: "Finished without usable results." },
  blocked: { label: "Blocked", tone: "warn", help: "Not run, because a task it depends on failed." },
};

export function TaskStateBadge({ state }: { state: TaskState }) {
  const s = TASK_STATE[state];
  const cls = s.tone === "run" ? "bg-run-soft text-run" : TONE_CLASS[s.tone];
  return (
    <span title={s.help} className={`inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-[11px] font-medium ${cls}`}>
      <Dot tone={s.tone} pulse={state === "running"} />
      {s.label}
    </span>
  );
}

/** Accessible hover/focus tooltip. */
export function Tooltip({ content, children, side = "top", className = "" }: { content: ReactNode; children: ReactNode; side?: "top" | "bottom"; className?: string }) {
  const id = useId();
  const [open, setOpen] = useState(false);
  return (
    <span
      className={`relative inline-flex ${className}`}
      onMouseEnter={() => setOpen(true)}
      onMouseLeave={() => setOpen(false)}
      onFocus={() => setOpen(true)}
      onBlur={() => setOpen(false)}
      aria-describedby={open ? id : undefined}
    >
      {children}
      {open && (
        <span
          id={id}
          role="tooltip"
          className={`animate-rise pointer-events-none absolute left-1/2 z-50 w-64 -translate-x-1/2 rounded-md border border-line-strong bg-surface-3 px-2.5 py-2 text-left text-xs leading-relaxed font-normal tracking-normal text-ink-2 normal-case shadow-lg ${side === "top" ? "bottom-full mb-2" : "top-full mt-2"}`}
        >
          {content}
        </span>
      )}
    </span>
  );
}

export function InfoTip({ text, label = "What does this mean?" }: { text: ReactNode; label?: string }) {
  return (
    <Tooltip content={text}>
      <button type="button" aria-label={label} className="focus-ring rounded-full text-ink-3 transition hover:text-ink-2">
        <Icon name="info" size={13} />
      </button>
    </Tooltip>
  );
}

export function Panel({
  title,
  icon,
  actions,
  children,
  className = "",
  bodyClassName = "p-4",
  hint,
}: {
  title?: ReactNode;
  icon?: Parameters<typeof Icon>[0]["name"];
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
  bodyClassName?: string;
  hint?: ReactNode;
}) {
  return (
    <section className={`panel min-w-0 ${className}`}>
      {title && (
        <header className="panel-head">
          {icon && <Icon name={icon} size={15} className="text-ink-3" />}
          <h2 className="text-[13px] font-semibold text-ink">{title}</h2>
          {hint && <InfoTip text={hint} />}
          <div className="ml-auto flex items-center gap-2">{actions}</div>
        </header>
      )}
      <div className={bodyClassName}>{children}</div>
    </section>
  );
}

export function Empty({ title, children, icon = "spark" }: { title?: string; children?: ReactNode; icon?: Parameters<typeof Icon>[0]["name"] }) {
  return (
    <div className="flex flex-col items-center justify-center px-6 py-10 text-center">
      <div className="mb-3 grid h-9 w-9 place-items-center rounded-full border border-line bg-surface-2 text-ink-3">
        <Icon name={icon} size={16} />
      </div>
      {title && <p className="text-sm font-medium text-ink-2">{title}</p>}
      {children && <div className="mt-1 max-w-sm text-xs leading-relaxed text-ink-3">{children}</div>}
    </div>
  );
}

export function Loading({ label = "Loading" }: { label?: string }) {
  return (
    <div className="flex items-center gap-2 px-4 py-8 text-sm text-ink-3" role="status">
      <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-line-strong border-t-accent" />
      {label}…
    </div>
  );
}

export function ErrorNote({ message, className = "" }: { message: string | null; className?: string }) {
  if (!message) return null;
  return (
    <p role="alert" className={`flex items-start gap-2 rounded-md border border-bad/30 bg-bad-soft px-3 py-2 text-sm text-bad ${className}`}>
      <Icon name="alert" size={15} className="mt-0.5" />
      <span className="min-w-0 break-words">{message}</span>
    </p>
  );
}

export function Tabs<T extends string>({ tabs, value, onChange }: { tabs: { key: T; label: ReactNode }[]; value: T; onChange: (t: T) => void }) {
  return (
    <div role="tablist" className="flex gap-5 overflow-x-auto border-b border-line px-1">
      {tabs.map((t) => (
        <button key={t.key} role="tab" aria-selected={value === t.key} className="tab focus-ring shrink-0" onClick={() => onChange(t.key)}>
          {t.label}
        </button>
      ))}
    </div>
  );
}

export function Count({ n }: { n: number }) {
  return <span className="ml-1 rounded bg-surface-3 px-1 py-px text-[10.5px] font-medium text-ink-3 tnum">{n}</span>;
}

/** Pretty-printed JSON: shown as text, never interpreted. */
export function JsonBlock({ value, maxHeight = "16rem" }: { value: unknown; maxHeight?: string }) {
  return (
    <pre style={{ maxHeight }} className="mono overflow-auto rounded-md border border-line bg-canvas p-3 text-[11.5px] leading-relaxed text-ink-2">
      {JSON.stringify(value, null, 2)}
    </pre>
  );
}

export function KeyValue({ items }: { items: [ReactNode, ReactNode][] }) {
  return (
    <dl className="grid grid-cols-[minmax(7rem,auto)_1fr] gap-x-4 gap-y-1.5 text-[13px]">
      {items.map(([k, v], i) => (
        <div key={i} className="contents">
          <dt className="text-ink-3">{k}</dt>
          <dd className="min-w-0 break-words text-ink">{v}</dd>
        </div>
      ))}
    </dl>
  );
}

export function ExternalLink({ href, children, className = "" }: { href: string | undefined; children: ReactNode; className?: string }) {
  if (!href) return <span className={className}>{children}</span>;
  return (
    <a href={href} target="_blank" rel="noopener noreferrer nofollow" className={`focus-ring inline-flex items-center gap-1 hover:underline ${className}`}>
      {children}
      <Icon name="external" size={11} className="opacity-60" />
    </a>
  );
}
