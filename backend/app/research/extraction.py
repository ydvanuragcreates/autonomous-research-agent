"""Structured fact extraction from fetched pages, followed by verification in code.

The output schema is built per call: when the entities and attributes are known, `subject` and
`attribute` are enums, so constrained decoders cannot invent an entity or rename an attribute, and
findings land in the right coverage cell.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field, create_model

from app.core.logging import get_logger
from app.llm.errors import StructuredOutputError
from app.llm.gateway import LLMGateway
from app.llm.structured import generate_structured
from app.llm.types import Message
from app.llm.usage import UsageTracker
from app.orchestration import prompts
from app.orchestration.state import Finding
from app.research.config import ResearchConfig
from app.research.scoring import SourceScorer
from app.research.verification import verify_finding

log = get_logger(__name__)

OTHER_ATTRIBUTE = "other"
MAX_FINDINGS_PER_CHUNK = 8


_NON_FACT = re.compile(
    # Statements of absence (any continuation), or a bare placeholder such as "other" / "n/a".
    r"^(?:(?:not (?:specified|mentioned|stated|provided|available|found|given|listed)|no information"
    r"|no data|unknown|unspecified|none)\b.*|n/?a|other)$",
    re.IGNORECASE,
)


def is_non_fact(value: str) -> bool:
    """Models report absence as a 'finding' ("not specified"); absence is a gap, not a fact."""
    return bool(_NON_FACT.match(value.strip(" .'\"")))


@dataclass(frozen=True)
class PageText:
    source_id: str
    url: str
    title: str | None
    text: str


def chunk_text(text: str, size: int, max_chunks: int) -> list[str]:
    """Split on paragraph boundaries into at most `max_chunks` pieces of about `size` characters."""
    text = text.strip()
    if not text:
        return []
    chunks: list[str] = []
    current = ""
    for para in text.split("\n"):
        if current and len(current) + len(para) + 1 > size:
            chunks.append(current)
            if len(chunks) == max_chunks:
                return chunks
            current = ""
        while len(para) > size:  # a single huge paragraph
            chunks.append(para[:size])
            if len(chunks) == max_chunks:
                return chunks
            para = para[size:]
        current = f"{current}\n{para}" if current else para
    if current and len(chunks) < max_chunks:
        chunks.append(current)
    return chunks


def _choice(options: list[str]) -> Any:
    return Literal[tuple(options)]


def extraction_model(subjects: list[str], attributes: list[str]) -> type[BaseModel]:
    subject_type: Any = _choice(subjects) if subjects else str
    attribute_type: Any = _choice([*attributes, OTHER_ATTRIBUTE]) if attributes else str
    item = create_model(
        "ExtractedFinding",
        subject=(
            subject_type,
            Field(description="Who or what the fact is about", json_schema_extra={"maxLength": 120}),
        ),
        attribute=(
            attribute_type,
            Field(description="Which aspect the fact describes", json_schema_extra={"maxLength": 80}),
        ),
        value=(
            str,
            Field(
                description="The fact in a few words, e.g. 'Apache 2.0' or '$25 per month'",
                json_schema_extra={"maxLength": 120},
            ),
        ),
        claim=(str, Field(description="One sentence stating the fact", json_schema_extra={"maxLength": 300})),
        quote=(
            str,
            Field(
                description="The sentence from the page that states the fact, copied exactly",
                json_schema_extra={"maxLength": 400},
            ),
        ),
    )
    findings_type: Any = list[item]
    return create_model(
        "ExtractedFindings",
        findings=(
            findings_type,
            Field(default_factory=list, json_schema_extra={"maxItems": MAX_FINDINGS_PER_CHUNK}),
        ),
    )


@dataclass
class ExtractionOutcome:
    findings: list[Finding]
    chunks: int = 0
    failed_chunks: int = 0


async def extract_findings(
    gateway: LLMGateway,
    *,
    page: PageText,
    task_id: str,
    question: str,
    subjects: list[str],
    attributes: list[str],
    scorer: SourceScorer,
    config: ResearchConfig,
    profile: str | None,
    usage: UsageTracker,
) -> ExtractionOutcome:
    model = extraction_model(subjects, attributes)
    outcome = ExtractionOutcome(findings=[])
    header = [f"Research question: {question}"]
    if subjects:
        header.append("Subjects: " + ", ".join(subjects))
    if attributes:
        header.append("Attributes: " + ", ".join(attributes))
    header.append(f"Page: {page.title or ''} ({page.url})")
    context = f"{page.title or ''} {page.url}"
    known = {s.lower() for s in subjects}

    for chunk in chunk_text(page.text, config.chunk_chars, config.max_chunks_per_page):
        outcome.chunks += 1
        content = "\n".join(header) + f"\n\n<page_text>\n{chunk}\n</page_text>"
        try:
            result = await generate_structured(
                gateway,
                [Message.system(prompts.EXTRACT_SYSTEM), Message.user(content)],
                model,
                profile=profile,
                role="extract",
                usage=usage,
                node="extract",
            )
        except StructuredOutputError as exc:
            outcome.failed_chunks += 1
            log.warning("extract.failed", url=page.url, error=str(exc)[:200])
            continue
        for item in getattr(result, "findings", [])[:MAX_FINDINGS_PER_CHUNK]:
            subject, attribute = str(item.subject).strip(), str(item.attribute).strip()
            value, quote = item.value.strip(), item.quote.strip()
            if not (subject and attribute and value) or is_non_fact(value):
                continue
            check = verify_finding(
                subject=subject,
                value=value,
                quote=quote,
                page_text=page.text,
                context=context,
                check_subject=subject.lower() in known,
                threshold=config.quote_match_threshold,
                min_quote_chars=config.min_quote_chars,
                subject_window=config.subject_window_chars,
                other_subjects=tuple(subjects),
            )
            source_type, score = scorer.classify(page.url, subject)
            outcome.findings.append(
                Finding(
                    id=Finding.make_id(page.source_id, subject, attribute, value),
                    task_id=task_id,
                    source_id=page.source_id,
                    url=page.url,
                    subject=subject,
                    attribute=attribute,
                    value=value,
                    claim=item.claim.strip(),
                    quote=quote,
                    quote_score=check.quote_score,
                    quote_verified=check.quote_verified,
                    value_grounded=check.value_grounded,
                    subject_grounded=check.subject_grounded,
                    verified=check.verified and score > 0,
                    reason=check.reason or (None if score > 0 else "source domain is denied"),
                    source_type=source_type,
                    source_score=score,
                )
            )
    return outcome
