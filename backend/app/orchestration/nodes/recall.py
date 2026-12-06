"""Recall: load what earlier runs of the same session verified (architecture §8, follow-up runs).

Recalled findings enter the state like this run's own findings, so coverage, evaluation and the report
treat them the same way; their quotes were checked against the page when first extracted. Planning then
targets only the cells that are still missing, conflicting or weak.
"""

from __future__ import annotations

from typing import Any

from app.core.logging import get_logger
from app.orchestration.deps import GraphDeps
from app.orchestration.nodes.common import emit
from app.orchestration.state import ResearchState

log = get_logger(__name__)


def make_recall(deps: GraphDeps) -> Any:
    async def recall(state: ResearchState) -> dict[str, Any]:
        session_id = state.get("session_id")
        if not session_id or deps.recall is None or state.get("recalled") is not None:
            return {}
        try:
            found = await deps.recall(session_id, state.get("run_id", ""))
        except Exception as exc:
            log.warning("recall.failed", error=type(exc).__name__)
            emit(deps, state, "recall_failed", reason=type(exc).__name__)
            return {"recalled": 0}
        emit(
            deps,
            state,
            "session_recalled",
            findings=len(found.findings),
            sources=len(found.sources),
            runs=found.run_ids,
        )
        return {
            "findings": {f.id: f for f in found.findings},
            "sources": {s.id: s for s in found.sources},
            "recalled": len(found.findings),
        }

    return recall
