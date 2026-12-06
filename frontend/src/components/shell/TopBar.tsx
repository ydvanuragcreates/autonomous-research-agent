import { useState } from "react";
import { api, getToken, setToken } from "../../api/client";
import { useLoad } from "../../hooks/common";
import { currentTheme, setTheme, type Theme } from "../../lib/theme";
import { Dot, Icon, Tooltip } from "../ui";

function SystemStatus() {
  const ready = useLoad(() => api.ready(), "ready", 30000);
  const r = ready.data;
  if (!r) return null;
  const checks = Object.entries(r.checks ?? {});
  const ok = r.status === "ready";
  return (
    <Tooltip
      side="bottom"
      content={
        <div className="space-y-1">
          <div className="font-medium text-ink">{ok ? "All systems ready" : "Some systems are not ready"}</div>
          <div>
            Default model profile: <span className="mono text-ink">{r.default_profile ?? "?"}</span> ({r.provider ?? "?"})
          </div>
          {checks.map(([name, pass]) => (
            <div key={name} className="flex items-center gap-1.5">
              <Dot tone={pass ? "good" : "bad"} /> {name === "llm" ? "language model" : name}: {pass ? "ok" : "not reachable"}
            </div>
          ))}
        </div>
      }
    >
      <span tabIndex={0} className="focus-ring hidden items-center gap-2 rounded-full border border-line px-2.5 py-1 text-[11.5px] text-ink-2 sm:inline-flex">
        <Dot tone={ok ? "good" : "bad"} pulse={!ok} />
        <span className="mono">{r.default_profile ?? "model"}</span>
        <span className="text-ink-3">{ok ? "ready" : "degraded"}</span>
      </span>
    </Tooltip>
  );
}

export function ThemeToggle() {
  const [theme, setLocal] = useState<Theme>(currentTheme());
  const next: Theme = theme === "dark" ? "light" : "dark";
  return (
    <button
      className="btn btn-ghost focus-ring px-2!"
      aria-label={`Switch to ${next} theme`}
      title={`Switch to ${next} theme`}
      onClick={() => {
        setTheme(next);
        setLocal(next);
      }}
    >
      <Icon name={theme === "dark" ? "sun" : "moon"} size={16} />
    </button>
  );
}

export function TopBar({ title, onMenu, authRequired }: { title: string; onMenu: () => void; authRequired: boolean }) {
  return (
    <header className="flex h-13 shrink-0 items-center gap-3 border-b border-line bg-surface/80 px-4 backdrop-blur">
      <button className="btn btn-ghost focus-ring px-2! lg:hidden" aria-label="Open navigation" onClick={onMenu}>
        <Icon name="menu" size={17} />
      </button>
      <h1 className="min-w-0 truncate text-[13px] font-medium text-ink-2">{title}</h1>
      <div className="ml-auto flex items-center gap-1.5">
        <SystemStatus />
        {authRequired && (
          <a href="#/settings" className="btn btn-danger focus-ring py-1! text-xs">
            <Icon name="key" size={14} /> Sign in
          </a>
        )}
        <ThemeToggle />
      </div>
    </header>
  );
}

/** Shown when the API refuses the request: explains the token and takes it inline. */
export function AuthBanner() {
  const [value, setValue] = useState(getToken());
  return (
    <div className="animate-rise border-b border-warn/30 bg-warn-soft px-4 py-3">
      <div className="mx-auto flex max-w-5xl flex-wrap items-center gap-3">
        <Icon name="key" size={18} className="text-warn" />
        <div className="min-w-0 flex-1 text-[13px] text-ink">
          <span className="font-medium">This server needs an access token.</span>{" "}
          <span className="text-ink-2">
            Paste the <span className="mono">API_TOKEN</span> value from the server's <span className="mono">.env</span>. It stays in this
            browser tab only.
          </span>
        </div>
        <form
          className="flex w-full gap-2 sm:w-auto"
          onSubmit={(e) => {
            e.preventDefault();
            setToken(value.trim());
          }}
        >
          <input
            type="password"
            autoComplete="off"
            className="input py-1.5! sm:w-64"
            placeholder="Access token"
            aria-label="Access token"
            value={value}
            onChange={(e) => setValue(e.target.value)}
          />
          <button className="btn btn-primary focus-ring" disabled={!value.trim()}>
            Sign in
          </button>
        </form>
      </div>
    </div>
  );
}
