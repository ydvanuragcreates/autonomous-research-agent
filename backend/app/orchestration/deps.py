"""Runtime dependencies of the research graph.

Nodes are built as closures over `GraphDeps`, so services never enter the checkpointed state.
Per-run tool resources (budget and result cache) are shared by all tasks of a run, including
parallel ones, and are rebuilt from the state's usage counters after a restart.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.llm.gateway import LLMGateway
from app.research.config import ResearchConfig
from app.research.scoring import SourceScorer
from app.tools.cache import MemoryToolCache, ToolResultCache
from app.tools.executor import ToolBudget, ToolExecutor
from app.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from app.persistence.store import Recall

EventSink = Callable[[str, str, dict[str, Any]], None]  # (run_id, event_type, data)
CacheFactory = Callable[[str], ToolResultCache]  # run_id -> cache
RecallFn = Callable[[str, str], Awaitable["Recall"]]  # (session_id, current run_id) -> recall
AuditFn = Callable[[str, str, str | None, dict[str, Any]], Awaitable[None]]  # actor, event, run_id, details


def _memory_cache(run_id: str) -> ToolResultCache:
    return MemoryToolCache()


async def _no_audit(actor: str, event: str, run_id: str | None, details: dict[str, Any]) -> None:
    return None


def _no_events(run_id: str, event_type: str, data: dict[str, Any]) -> None:
    return None


@dataclass
class RunResources:
    budget: ToolBudget
    cache: ToolResultCache = field(default_factory=MemoryToolCache)


@dataclass
class GraphDeps:
    gateway: LLMGateway
    registry: ToolRegistry
    executor: ToolExecutor
    emit: EventSink = _no_events
    research: ResearchConfig = field(default_factory=ResearchConfig)
    cache_factory: CacheFactory = _memory_cache
    recall: RecallFn | None = None
    audit: AuditFn = _no_audit
    max_actions: int = 3  # side-effecting calls proposed per run (each needs approval)
    _runs: dict[str, RunResources] = field(default_factory=dict)

    @property
    def scorer(self) -> SourceScorer:
        return SourceScorer(self.research)

    def resources(self, run_id: str, *, max_tool_calls: int, used: int) -> RunResources:
        res = self._runs.get(run_id)
        if res is None:
            res = RunResources(
                budget=ToolBudget(max_calls=max_tool_calls, used=used), cache=self.cache_factory(run_id)
            )
            self._runs[run_id] = res
        return res

    def release(self, run_id: str) -> None:
        self._runs.pop(run_id, None)
