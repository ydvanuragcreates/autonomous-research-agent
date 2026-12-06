import { useState } from "react";
import { api } from "../../api/client";
import { useLoad } from "../../hooks/common";
import { useWorkspace } from "../../hooks/useWorkspace";
import { Empty, ErrorNote, Loading, Tabs } from "../ui";
import { ApprovalCard } from "./ApprovalCard";

type View = "pending" | "history";

export function ApprovalsCenter() {
  const { changed } = useWorkspace();
  const [view, setView] = useState<View>("pending");
  const [version, setVersion] = useState(0);
  const pending = useLoad(() => api.approvals({ status: "pending" }), `p:${version}`, 8000);
  const all = useLoad(() => api.approvals({}), `a:${version}:${view}`);
  const decided = (all.data ?? []).filter((a) => a.status !== "pending").sort((a, b) => (b.decided_at ?? b.created_at).localeCompare(a.decided_at ?? a.created_at));
  const onDecided = () => {
    setVersion((v) => v + 1);
    changed();
  };
  const list = view === "pending" ? pending : all;

  return (
    <div className="mx-auto max-w-4xl px-4 py-8 sm:px-6">
      <p className="eyebrow">Human in the loop</p>
      <h2 className="mt-1.5 text-[24px] font-semibold tracking-tight text-ink">Approvals center</h2>
      <p className="mt-1.5 max-w-2xl text-sm leading-relaxed text-ink-2">
        The agent never changes anything on its own. Every action that writes or deletes data stops here and waits. You see the exact tool and
        arguments; approving runs that call exactly, and the paused research resumes.
      </p>

      <div className="mt-6">
        <Tabs
          tabs={[
            { key: "pending", label: `Waiting for you${pending.data?.length ? ` (${pending.data.length})` : ""}` },
            { key: "history", label: "Decided" },
          ]}
          value={view}
          onChange={setView}
        />
      </div>

      <div className="mt-5 space-y-4">
        <ErrorNote message={list.error} />
        {!list.data && !list.error && <Loading label="Loading approvals" />}
        {view === "pending" &&
          pending.data &&
          (pending.data.length ? (
            pending.data.map((a) => <ApprovalCard key={a.id} approval={a} onDecided={onDecided} showRun />)
          ) : (
            <div className="panel">
              <Empty title="Nothing is waiting for you" icon="shield">
                When a run proposes an action (for example, saving the report to a file), it appears here.
              </Empty>
            </div>
          ))}
        {view === "history" &&
          all.data &&
          (decided.length ? (
            decided.map((a) => <ApprovalCard key={a.id} approval={a} onDecided={onDecided} showRun />)
          ) : (
            <div className="panel">
              <Empty title="No decisions yet" icon="shield" />
            </div>
          ))}
      </div>
    </div>
  );
}
