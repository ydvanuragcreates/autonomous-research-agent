import { useState, type ReactNode } from "react";
import { api, getToken, setToken } from "../../api/client";
import { useLoad } from "../../hooks/common";
import { currentTheme, inspectorEnabled, setInspectorEnabled, setTheme, type Theme } from "../../lib/theme";
import { Badge, Dot, ErrorNote, KeyValue, Loading, Panel } from "../ui";

export function SettingsPage() {
  const [token, setTokenInput] = useState(getToken());
  const [saved, setSaved] = useState(false);
  const [theme, setThemeState] = useState<Theme>(currentTheme());
  const [inspector, setInspector] = useState(inspectorEnabled());
  const ready = useLoad(() => api.ready(), "ready");
  const models = useLoad(() => api.models(), "models");

  return (
    <div className="mx-auto max-w-3xl space-y-5 px-4 py-8 sm:px-6">
      <div>
        <p className="eyebrow">Preferences</p>
        <h2 className="mt-1.5 text-[24px] font-semibold tracking-tight text-ink">Settings</h2>
      </div>

      <Panel title="Access token" icon="key">
        <p className="text-[12.5px] leading-relaxed text-ink-2">
          Needed when the server sets <span className="mono">API_TOKEN</span>. It is kept in this tab's session storage only and sent only to
          this site.
        </p>
        <form
          className="mt-3 flex flex-wrap gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            setToken(token.trim());
            setSaved(true);
            window.setTimeout(() => setSaved(false), 1500);
          }}
        >
          <input type="password" autoComplete="off" className="input min-w-60 flex-1" placeholder="Access token" aria-label="Access token" value={token} onChange={(e) => setTokenInput(e.target.value)} />
          <button className="btn btn-primary focus-ring">{saved ? "Saved" : "Save"}</button>
          {token && (
            <button
              type="button"
              className="btn btn-ghost focus-ring"
              onClick={() => {
                setTokenInput("");
                setToken("");
              }}
            >
              Clear
            </button>
          )}
        </form>
      </Panel>

      <Panel title="Appearance" icon="sun">
        <div className="flex gap-2" role="radiogroup" aria-label="Theme">
          {(["dark", "light"] as const).map((t) => (
            <button
              key={t}
              role="radio"
              aria-checked={theme === t}
              className={`focus-ring rounded-lg border px-4 py-2 text-[13px] capitalize transition ${theme === t ? "border-accent bg-accent-soft text-ink" : "border-line text-ink-2 hover:bg-surface-2"}`}
              onClick={() => {
                setTheme(t);
                setThemeState(t);
              }}
            >
              {t}
            </button>
          ))}
        </div>
      </Panel>

      <Panel title="Technical inspector" icon="terminal">
        <label className="flex items-start gap-3 text-[13px] text-ink">
          <input
            type="checkbox"
            className="mt-0.5 accent-[var(--accent)]"
            checked={inspector}
            onChange={(e) => {
              setInspector(e.target.checked);
              setInspectorEnabled(e.target.checked);
            }}
          />
          <span>
            Show technical details on research runs by default
            <span className="block text-[12px] text-ink-3">Model and MCP connection details, tool calls, task IDs, raw events and the audit trail.</span>
          </span>
        </label>
      </Panel>

      <Panel title="System status" icon="cpu">
        {ready.error ? (
          <ErrorNote message={ready.error} />
        ) : !ready.data ? (
          <Loading />
        ) : (
          <KeyValue
            items={[
              ["Status", <Badge tone={ready.data.status === "ready" ? "good" : "bad"}>{ready.data.status ?? "unknown"}</Badge>],
              ["Default profile", <span className="mono">{ready.data.default_profile ?? "–"}</span>],
              ["Provider", ready.data.provider ?? "–"],
              ...Object.entries(ready.data.checks ?? {}).map(
                ([k, v]) =>
                  [
                    k === "llm" ? "Language model" : k,
                    <span className="inline-flex items-center gap-1.5">
                      <Dot tone={v ? "good" : "bad"} /> {v ? "reachable" : "not reachable"}
                    </span>,
                  ] as [string, ReactNode],
              ),
            ]}
          />
        )}
      </Panel>

      <Panel title="Model profiles" icon="layers">
        {models.error ? (
          <ErrorNote message={models.error} />
        ) : !models.data ? (
          <Loading />
        ) : (
          <ul className="divide-y divide-line">
            {models.data.map((m) => (
              <li key={m.name} className="flex flex-wrap items-center gap-2 py-2 text-[13px]">
                <Dot tone={m.available ? "good" : "muted"} />
                <span className="font-medium text-ink">{m.name}</span>
                <span className="mono text-[11.5px] text-ink-3">
                  {m.provider} · {m.model}
                </span>
                {m.is_default && <Badge tone="info">default</Badge>}
                {!m.available && <Badge>not configured</Badge>}
              </li>
            ))}
          </ul>
        )}
      </Panel>
    </div>
  );
}
