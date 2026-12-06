import { useState } from "react";
import { api, errorText } from "../../api/client";
import { ErrorNote, Icon } from "../ui";

export function ClarificationCard({ runId, questions, onAnswered }: { runId: string; questions: string[]; onAnswered: () => void }) {
  const [answer, setAnswer] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    if (!answer.trim()) return;
    setBusy(true);
    setError(null);
    try {
      await api.clarify(runId, answer.trim());
      setAnswer("");
      onAnswered();
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(false);
    }
  };
  return (
    <article className="panel animate-rise overflow-hidden border-warn/40">
      <header className="flex items-center gap-2 bg-warn-soft px-4 py-3">
        <Icon name="info" size={16} className="text-warn" />
        <h3 className="text-[13.5px] font-semibold text-ink">The agent needs a clarification before it continues</h3>
      </header>
      <div className="space-y-3 px-4 py-4">
        <ul className="list-disc space-y-1 pl-5 text-[13.5px] text-ink">
          {questions.map((q) => (
            <li key={q}>{q}</li>
          ))}
        </ul>
        <form
          className="flex flex-wrap gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            void submit();
          }}
        >
          <input className="input min-w-60 flex-1" value={answer} maxLength={4000} onChange={(e) => setAnswer(e.target.value)} placeholder="Your answer" aria-label="Your answer" />
          <button className="btn btn-primary focus-ring" disabled={busy || !answer.trim()}>
            {busy ? "Sending…" : "Answer & resume"}
          </button>
        </form>
        <ErrorNote message={error} />
      </div>
    </article>
  );
}

export function FollowUpCard({ sessionId, parentRunId, onStarted }: { sessionId: string; parentRunId: string; onStarted: (runId: string) => void }) {
  const [objective, setObjective] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    if (!objective.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const run = await api.followUp(sessionId, objective.trim(), parentRunId, null);
      setObjective("");
      onStarted(run.id);
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(false);
    }
  };
  return (
    <section className="panel px-4 py-4">
      <h3 className="text-[13.5px] font-semibold text-ink">Ask a follow-up</h3>
      <p className="mt-0.5 text-[12px] text-ink-3">
        Starts a new run in this session. It reuses the verified findings above and researches only what is new.
      </p>
      <form
        className="mt-3 flex flex-wrap gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <input
          className="input min-w-60 flex-1"
          value={objective}
          maxLength={8000}
          placeholder="e.g. And how do their enterprise plans compare?"
          aria-label="Follow-up objective"
          onChange={(e) => setObjective(e.target.value)}
        />
        <button className="btn btn-primary focus-ring" disabled={busy || !objective.trim()}>
          {busy ? "Starting…" : "Research follow-up"}
        </button>
      </form>
      <ErrorNote message={error} className="mt-2" />
    </section>
  );
}
