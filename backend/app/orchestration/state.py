"""Research workflow state and the structured outputs the LLM produces.

The graph state holds plan, results and source metadata. Large content (page text) never enters the
state: tasks keep concise notes, and Phase 5 moves sources and findings into Postgres.
"""

from __future__ import annotations

import hashlib
import operator
from enum import StrEnum
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, Field

# ---- LLM structured outputs -------------------------------------------------------------------
#
# Length and count bounds are schema-only hints (not validated): local constrained decoders enforce
# them, which stops small models from writing one string until the output-token limit truncates the
# JSON (observed with qwen2.5:3b). Hosted providers that reject these keywords strip them
# (AnthropicProvider). Callers still cap counts in code.


def _hint(**bounds: int) -> dict[str, Any]:
    return {"json_schema_extra": bounds}


Short = Annotated[str, Field(**_hint(maxLength=120))]
Sentence = Annotated[str, Field(**_hint(maxLength=300))]


class TaskSpec(BaseModel):
    """Structured interpretation of the user's objective (Task Understanding)."""

    goal: Sentence = Field(description="One-sentence statement of what the user wants to know or get")
    deliverable: Short = Field(
        default="research report", description="Expected output, e.g. comparison report"
    )
    entities: list[Short] = Field(
        default_factory=list, description="Entities explicitly named by the user", **_hint(maxItems=12)
    )
    discover_entities: bool = Field(
        default=False, description="True if the entities to research must first be found (e.g. 'top five X')"
    )
    entity_type: Short | None = Field(
        default=None, description="What kind of entity, e.g. 'AI recruitment platform'"
    )
    entity_count: int | None = Field(default=None, description="How many entities to find, if stated")
    attributes: list[Short] = Field(
        default_factory=list, description="Aspects to research or compare", **_hint(maxItems=10)
    )
    constraints: list[Short] = Field(
        default_factory=list, description="Time range, region, sources, scope limits", **_hint(maxItems=8)
    )
    needs_clarification: bool = Field(
        default=False, description="True only if the request cannot be researched without an answer"
    )
    clarification_questions: list[Sentence] = Field(default_factory=list, **_hint(maxItems=3))
    actions: list[Sentence] = Field(
        default_factory=list,
        description=(
            "Actions the user explicitly asked to be carried out after the research, e.g. "
            "'save the report to reports/x.md'. Empty for pure research requests."
        ),
        **_hint(maxItems=3),
    )


class PlannedTask(BaseModel):
    id: Annotated[str, Field(**_hint(maxLength=20))] = Field(description="Short unique id such as t1")
    title: Short
    kind: Literal["discover", "research", "analyze"]
    question: Sentence = Field(description="The specific question this task answers")
    depends_on: list[Annotated[str, Field(**_hint(maxLength=20))]] = Field(
        default_factory=list, description="Ids of tasks that must finish first", **_hint(maxItems=8)
    )


class PlanOutput(BaseModel):
    tasks: list[PlannedTask] = Field(**_hint(maxItems=10))


class DiscoveredEntities(BaseModel):
    entities: list[Short] = Field(
        description="Names of the entities found, most relevant first", **_hint(maxItems=15)
    )


class GapItem(BaseModel):
    question: Sentence = Field(description="A specific research question that would fill the gap")
    reason: Sentence


class EvaluationVerdict(BaseModel):
    sufficient: bool = Field(description="True if the findings answer the objective well enough")
    gaps: list[GapItem] = Field(
        default_factory=list, description="Most important missing information", **_hint(maxItems=3)
    )


# ---- workflow records -------------------------------------------------------------------------


class TaskKind(StrEnum):
    DISCOVER = "discover"
    RESEARCH = "research"
    ANALYZE = "analyze"


class TaskStatus(StrEnum):
    PENDING = "pending"
    DONE = "done"
    FAILED = "failed"
    BLOCKED = "blocked"  # a dependency failed


class Evidence(StrEnum):
    PAGES = "pages"  # at least one source page was read
    SNIPPETS_ONLY = "snippets_only"  # only search snippets were seen
    NONE = "none"  # no external evidence (analysis tasks, or nothing found)


class PlanTask(BaseModel):
    id: str
    title: str
    kind: TaskKind
    question: str
    depends_on: list[str] = Field(default_factory=list)
    status: TaskStatus = TaskStatus.PENDING
    attempts: int = 0
    round: int = 0
    entity: str | None = None
    attribute: str | None = None  # set on tasks that target one coverage cell
    error: str | None = None


class TaskResult(BaseModel):
    task_id: str
    notes: str
    evidence: Evidence
    source_ids: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)  # discover tasks only
    steps: int = 0
    pages_read: int = 0
    findings: int = 0  # extracted from pages read by this task
    verified: int = 0  # of which passed verification


class SourceType(StrEnum):
    PRIMARY = "primary"  # official site, regulator, filing, the project's own repository
    REFERENCE = "reference"  # encyclopaedias, standards bodies, academic
    SECONDARY = "secondary"  # press, analysts, documentation aggregators
    COMMUNITY = "community"  # blogs, forums, listicles
    UNKNOWN = "unknown"


class Source(BaseModel):
    id: str
    url: str  # canonical URL
    title: str | None = None
    kind: Literal["page", "search_result"]
    task_ids: list[str] = Field(default_factory=list)
    source_type: SourceType = SourceType.UNKNOWN  # subject-independent classification
    score: float = 0.5

    @staticmethod
    def make_id(url: str) -> str:
        return "src_" + hashlib.sha256(url.strip().encode()).hexdigest()[:10]


class Finding(BaseModel):
    """One fact extracted from a page, with the result of checking it against that page's text."""

    id: str
    task_id: str
    source_id: str
    url: str
    subject: str
    attribute: str
    value: str
    claim: str
    quote: str
    quote_score: float  # 0-100 fuzzy alignment of the quote against the page text
    quote_verified: bool
    value_grounded: bool  # the value is stated in the quote
    subject_grounded: bool | None  # the subject is named near the quote (None: not checked)
    verified: bool
    reason: str | None = None  # why verification failed
    source_type: SourceType = SourceType.UNKNOWN  # relative to this finding's subject
    source_score: float = 0.5

    @staticmethod
    def make_id(source_id: str, subject: str, attribute: str, value: str) -> str:
        key = "|".join(x.strip().lower() for x in (source_id, subject, attribute, value))
        return "f_" + hashlib.sha256(key.encode()).hexdigest()[:10]


class CellStatus(StrEnum):
    COVERED = "covered"  # at least one verified finding from a source at or above the score threshold
    WEAK = "weak"  # verified, but only from low-scoring sources
    CONFLICT = "conflict"  # verified findings disagree
    MISSING = "missing"  # no verified finding


class CoverageCell(BaseModel):
    subject: str
    attribute: str
    status: CellStatus
    finding_ids: list[str] = Field(default_factory=list)  # verified, best source first
    values: list[str] = Field(default_factory=list)  # one representative value per agreeing group
    unverified: int = 0


class Coverage(BaseModel):
    subjects: list[str]
    attributes: list[str]
    cells: list[CoverageCell]

    def cell(self, subject: str, attribute: str) -> CoverageCell | None:
        return next((c for c in self.cells if c.subject == subject and c.attribute == attribute), None)

    def count(self, status: CellStatus) -> int:
        return sum(1 for c in self.cells if c.status is status)

    @property
    def ratio(self) -> float:
        good = self.count(CellStatus.COVERED) + self.count(CellStatus.WEAK)
        return good / len(self.cells) if self.cells else 0.0


class Gap(BaseModel):
    question: str
    reason: str = ""
    subject: str | None = None
    attribute: str | None = None


class Evaluation(BaseModel):
    round: int
    sufficient: bool
    gaps: list[Gap] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)  # deterministic findings (failed tasks, weak evidence)
    coverage: Coverage | None = None
    verification_rate: float | None = None


class ReportMetrics(BaseModel):
    findings: int = 0
    verified_findings: int = 0
    verification_rate: float | None = None  # verified / extracted
    cited_findings: int = 0
    citations: int = 0  # citation markers in the final report
    uncited_paragraphs: int = 0
    coverage_ratio: float | None = None
    conflicts: int = 0


class Report(BaseModel):
    markdown: str
    cited_source_ids: list[str] = Field(default_factory=list)
    is_partial: bool = False
    warnings: list[str] = Field(default_factory=list)
    metrics: ReportMetrics = Field(default_factory=ReportMetrics)


class UsageDelta(BaseModel):
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    cost_complete: bool = True  # False once any call had an unknown price
    tool_calls: int = 0

    def __add__(self, other: UsageDelta) -> UsageDelta:
        return UsageDelta(
            llm_calls=self.llm_calls + other.llm_calls,
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cost_usd=self.cost_usd + other.cost_usd,
            cost_complete=self.cost_complete and other.cost_complete,
            tool_calls=self.tool_calls + other.tool_calls,
        )


# ---- reducers ---------------------------------------------------------------------------------


def merge_tasks(left: dict[str, PlanTask], right: dict[str, PlanTask]) -> dict[str, PlanTask]:
    return {**left, **right}


def merge_results(left: dict[str, TaskResult], right: dict[str, TaskResult]) -> dict[str, TaskResult]:
    return {**left, **right}


def merge_sources(left: dict[str, Source], right: dict[str, Source]) -> dict[str, Source]:
    """Same URL found by several tasks: keep one record; a fetched page outranks a search hit."""
    merged = dict(left)
    for key, source in right.items():
        existing = merged.get(key)
        if existing is None:
            merged[key] = source
            continue
        merged[key] = existing.model_copy(
            update={
                "kind": "page" if "page" in (existing.kind, source.kind) else "search_result",
                "title": existing.title or source.title,
                "task_ids": sorted(set(existing.task_ids) | set(source.task_ids)),
            }
        )
    return merged


def merge_findings(left: dict[str, Finding], right: dict[str, Finding]) -> dict[str, Finding]:
    """Identical findings (same source, subject, attribute, value) collapse; a verified copy wins."""
    merged = dict(left)
    for key, finding in right.items():
        if key not in merged or (finding.verified and not merged[key].verified):
            merged[key] = finding
    return merged


def add_usage(left: UsageDelta, right: UsageDelta) -> UsageDelta:
    return left + right


# ---- actions (Phase 6) ------------------------------------------------------------------------


class ActionStatus(StrEnum):
    PROPOSED = "proposed"  # awaiting a human decision
    APPROVED = "approved"
    REJECTED = "rejected"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    OUTCOME_UNKNOWN = "outcome_unknown"  # a previous attempt started but its result was never recorded
    SKIPPED = "skipped"  # e.g. the tool-call budget was exhausted


class ActionProposal(BaseModel):
    """A side-effecting tool call the model proposed for a user-requested action. It runs only after a
    human approves it, with exactly these arguments (placeholders aside, see nodes/act.py)."""

    id: str
    approval_id: str
    tool: str
    permission: str
    arguments: dict[str, Any]
    args_hash: str
    request: str  # the user's action request this call serves
    status: ActionStatus = ActionStatus.PROPOSED
    reason: str | None = None  # the reviewer's reason, or the failure
    result_preview: str = ""


class RunStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class ResearchState(TypedDict, total=False):
    run_id: str
    session_id: str | None
    recalled: int | None  # verified findings loaded from earlier runs of the session (None: not yet)
    objective: str
    profile: str | None
    limits: Any  # RunLimits (typed as Any to avoid an import cycle with budgets.py)
    clarification: str | None
    clarification_asked: bool
    task_spec: TaskSpec
    tasks: Annotated[dict[str, PlanTask], merge_tasks]
    results: Annotated[dict[str, TaskResult], merge_results]
    sources: Annotated[dict[str, Source], merge_sources]
    findings: Annotated[dict[str, Finding], merge_findings]
    entities: list[str]
    entities_expanded: bool
    round: int
    evaluation: Evaluation | None
    usage: Annotated[UsageDelta, add_usage]
    tainted: Annotated[bool, operator.or_]
    started_at: float
    stop_reason: str | None
    report: Report
    actions: dict[str, ActionProposal]
    status: RunStatus
