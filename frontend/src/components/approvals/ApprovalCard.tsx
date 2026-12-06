import { useState } from "react";
import { api, errorText } from "../../api/client";
import type { ActionProposal, Approval } from "../../api/types";
import { dateTime, shortId, toolName } from "../../lib/format";
import { GLOSSARY } from "../../lib/glossary";
import { href } from "../../lib/route";
import { riskOf, type Risk } from "../../lib/runModel";
import { Badge, ErrorNote, Icon, InfoTip, JsonBlock } from "../ui";

const RISK: Record<Risk, { label: string; tone: "good" | "warn" | "bad" }> = {
  low: { label: "Low risk", tone: "good" },
  medium: { label: "Medium risk", tone: "warn" },
  high: { label: "High risk", tone: "bad" },
};

/**
 * One pending side-effecting call. The reviewer sees the exact tool and arguments that will run (secret-looking
 * values masked by the server). Approving runs exactly this call, nothing else; nothing runs before a decision.
 */
export function ApprovalCard({ approval, onDecided, showRun = false }: { approval: Approval; onDecided: () => void; showRun?: boolean }) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const risk = RISK[riskOf(approval.permission)];
  const pending = approval.status === "pending";

  const decide = async (decision: "approve" | "reject") => {
    setBusy(decision);
    setError(null);
    try {
      await api.decide(approval.id, decision, reason.trim() || undefined);
      onDecided();
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(null);
    }
  };

  return (
    <article className={`panel overflow-hidden ${pending ? "border-warn/40" : ""}`}>
      <header className={`flex flex-wrap items-center gap-2 px-4 py-3 ${pending ? "bg-warn-soft" : "bg-surface-2/50"}`}>
        <Icon name="shield" size={16} className={pending ? "text-warn" : "text-ink-3"} />
        <h3 className="text-[13.5px] font-semibold text-ink">{pending ? "Approval required" : `Approval ${approval.status}`}</h3>
        <span className="inline-flex items-center gap-1">
          <Badge tone={risk.tone}>{risk.label}</Badge>
          <InfoTip text={GLOSSARY.risk} />
        </span>
        <span className="ml-auto text-[11.5px] text-ink-3">requested {dateTime(approval.created_at)}</span>
      </header>

      <div className="space-y-3 px-4 py-4">
        <div>
          <p className="text-[11.5px] text-ink-3">Requested action</p>
          <p className="mt-0.5 text-[14px] leading-snug text-ink">{approval.summary}</p>
        </div>
        <div className="grid gap-3 sm:grid-cols-2">
          <div>
            <p className="text-[11.5px] text-ink-3">Tool being invoked</p>
            <p className="mt-0.5 text-[13px] text-ink">
              {toolName(approval.tool)} <span className="mono text-[11.5px] text-ink-3">({approval.tool})</span>
            </p>
            <p className="mt-0.5 text-[11.5px] text-ink-3">
              Permission: <span className="mono">{approval.permission}</span>
            </p>
          </div>
          <div>
            <p className="text-[11.5px] text-ink-3">Why approval is needed</p>
            <p className="mt-0.5 text-[13px] text-ink-2">{approval.reason}</p>
          </div>
        </div>
        <div>
          <p className="mb-1 text-[11.5px] text-ink-3">Exact arguments that will be used</p>
          <JsonBlock value={approval.arguments} maxHeight="14rem" />
        </div>
        {showRun && (
          <a href={href({ page: "run", id: approval.run_id })} className="inline-flex items-center gap-1 text-[12px] text-accent-ink hover:underline">
            Open research run {shortId(approval.run_id)} <Icon name="chevronRight" size={12} />
          </a>
        )}

        {pending ? (
          <div className="flex flex-wrap items-center gap-2 border-t border-line pt-3">
            <input
              className="input min-w-48 flex-1"
              placeholder="Reason (optional, kept in the audit log)"
              value={reason}
              maxLength={1000}
              onChange={(e) => setReason(e.target.value)}
              aria-label="Decision reason"
            />
            <button className="btn btn-ok focus-ring" disabled={busy !== null} onClick={() => void decide("approve")}>
              <Icon name="check" size={14} /> {busy === "approve" ? "Approving…" : "Approve & run"}
            </button>
            <button className="btn btn-danger focus-ring" disabled={busy !== null} onClick={() => void decide("reject")}>
              {busy === "reject" ? "Rejecting…" : "Reject"}
            </button>
          </div>
        ) : (
          <div className="flex flex-wrap items-center gap-2 border-t border-line pt-3 text-[12.5px] text-ink-2">
            <Badge tone={approval.status === "approved" ? "good" : approval.status === "rejected" ? "bad" : "muted"}>{approval.status}</Badge>
            {approval.decided_by && <span>by {approval.decided_by}</span>}
            {approval.decided_at && <span className="text-ink-3">{dateTime(approval.decided_at)}</span>}
            {approval.decision_reason && <span className="text-ink-2">“{approval.decision_reason}”</span>}
          </div>
        )}
        <ErrorNote message={error} />
      </div>
    </article>
  );
}

const ACTION_TONE: Record<ActionProposal["status"], "good" | "bad" | "warn" | "muted" | "info"> = {
  proposed: "warn",
  approved: "info",
  rejected: "muted",
  succeeded: "good",
  failed: "bad",
  outcome_unknown: "warn",
  skipped: "muted",
};

const ACTION_LABEL: Record<ActionProposal["status"], string> = {
  proposed: "waiting for approval",
  approved: "approved",
  rejected: "rejected",
  succeeded: "done",
  failed: "failed",
  outcome_unknown: "outcome unknown",
  skipped: "skipped",
};

export function ActionList({ actions }: { actions: ActionProposal[] }) {
  if (!actions.length) return null;
  return (
    <ul className="divide-y divide-line">
      {actions.map((a) => (
        <li key={a.id} className="py-2.5 first:pt-0 last:pb-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-[13px] text-ink">{toolName(a.tool)}</span>
            <Badge tone={ACTION_TONE[a.status]}>{ACTION_LABEL[a.status]}</Badge>
          </div>
          <p className="mt-0.5 text-[12px] text-ink-3">For: {a.request}</p>
          {a.reason && a.status !== "succeeded" && <p className="mt-0.5 text-[12px] text-ink-2">{a.reason}</p>}
          {a.result_preview && <p className="mono mt-1 truncate text-[11px] text-ink-3">{a.result_preview}</p>}
        </li>
      ))}
    </ul>
  );
}
