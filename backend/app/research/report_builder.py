"""Deterministic parts of the report: finding labels, source numbering, the comparison table, citation
conversion and checks. The LLM only writes prose that cites finding labels (`[F3]`); everything a
reader could audit is produced here.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from app.orchestration.state import CellStatus, Coverage, Finding, Source
from app.research.coverage import group_values

MISSING_TEXT = "Not found in sources reviewed"
_LABEL_GROUP = re.compile(r"\[\s*(F\d+(?:\s*[,;]\s*F?\d+)*)\s*\]", re.IGNORECASE)
_BARE_NUMBER = re.compile(r"\[(\d{1,3})\]")
_CITATION = re.compile(r"\[(\d{1,3})\]")
_SPACE_BEFORE_PUNCT = re.compile(r"[ \t]+([.,;:)])")
_REPEAT = re.compile(r"(\[\d{1,3}\])(?:\s*\1)+")


def label_findings(findings: Iterable[Finding]) -> dict[str, Finding]:
    """Verified findings labelled F1..Fn, ordered by subject, attribute, then source score."""
    verified = sorted(
        (f for f in findings if f.verified),
        key=lambda f: (f.subject.lower(), f.attribute.lower(), -f.source_score, f.id),
    )
    return {f"F{i}": f for i, f in enumerate(verified, start=1)}


class SourceNumbering:
    """Numbers sources in order of first citation, so the reference list is contiguous."""

    def __init__(self, sources: dict[str, Source]) -> None:
        self._by_id = {s.id: s for s in sources.values()}
        self.order: list[str] = []

    def number(self, source_id: str) -> int:
        if source_id not in self.order:
            self.order.append(source_id)
        return self.order.index(source_id) + 1

    def cite(self, findings: Iterable[Finding]) -> str:
        numbers = sorted({self.number(f.source_id) for f in findings})
        return "".join(f"[{n}]" for n in numbers)

    def entries(self) -> list[tuple[int, Source | None, str]]:
        return [(i, self._by_id.get(sid), sid) for i, sid in enumerate(self.order, start=1)]


def _cell_text(text: str) -> str:
    return " ".join(text.replace("|", "/").split())


def comparison_table(coverage: Coverage, findings: dict[str, Finding], numbering: SourceNumbering) -> str:
    header = "| | " + " | ".join(_cell_text(a.capitalize()) for a in coverage.attributes) + " |"
    rule = "|---" * (len(coverage.attributes) + 1) + "|"
    rows = [header, rule]
    for subject in coverage.subjects:
        cells = []
        for attribute in coverage.attributes:
            cell = coverage.cell(subject, attribute)
            if cell is None or cell.status is CellStatus.MISSING:
                note = f" ({cell.unverified} unverified claim(s))" if cell and cell.unverified else ""
                cells.append(MISSING_TEXT + note)
                continue
            groups = group_values([findings[i] for i in cell.finding_ids if i in findings])
            parts = [f"{_cell_text(g[0].value)} {numbering.cite(g[:2])}" for g in groups[:3]]
            text = "; ".join(parts)
            if cell.status is CellStatus.CONFLICT:
                text += " (sources disagree)"
            elif cell.status is CellStatus.WEAK:
                text += " (low-authority source only)"
            cells.append(text)
        rows.append(f"| **{_cell_text(subject)}** | " + " | ".join(cells) + " |")
    return "\n".join(rows)


def findings_digest(labelled: dict[str, Finding], limit: int = 80) -> str:
    lines = []
    for label, f in list(labelled.items())[:limit]:
        lines.append(
            f"[{label}] {f.subject} | {f.attribute}: {f.value}. {f.claim} (source: {f.source_type.value})"
        )
    return "\n".join(lines)


def convert_citations(
    text: str, labelled: dict[str, Finding], numbering: SourceNumbering
) -> tuple[str, set[str], list[str]]:
    """[F3] -> [n]. Bare [n] markers are dropped: the model never saw source numbers, so they are invented."""
    warnings: list[str] = []
    bare = len(_BARE_NUMBER.findall(text))
    text = _BARE_NUMBER.sub("", text)
    if bare:
        warnings.append(f"Removed {bare} citation marker(s) that did not refer to a finding.")
    used: set[str] = set()
    unknown: set[str] = set()

    def replace(match: re.Match[str]) -> str:
        found = []
        for raw in re.split(r"\s*[,;]\s*", match.group(1)):
            label = "F" + raw.upper().lstrip("F")
            if label in labelled:
                used.add(label)
                found.append(labelled[label])
            else:
                unknown.add(label)
        return numbering.cite(found) if found else ""

    text = _LABEL_GROUP.sub(replace, text)
    text = _REPEAT.sub(r"\1", text)
    text = _SPACE_BEFORE_PUNCT.sub(r"\1", text)
    if unknown:
        warnings.append(f"Removed citation(s) of unknown findings: {', '.join(sorted(unknown))}.")
    return text, used, warnings


def strip_model_extras(text: str) -> str:
    """Drop a model-written title and any sources/references section; both are generated in code."""
    lines = [line for line in text.strip().splitlines() if not re.match(r"^#\s", line)]
    out: list[str] = []
    skipping = False
    for line in lines:
        if re.match(r"^##\s*(sources|references|bibliography)\b", line, re.IGNORECASE):
            skipping = True
            continue
        if skipping and line.startswith("## "):
            skipping = False
        if not skipping:
            out.append(line)
    return "\n".join(out).strip()


def uncited_units(text: str, min_chars: int = 120) -> int:
    """Paragraphs or list items of substance that carry no citation."""
    count = 0
    for raw_block in re.split(r"\n\s*\n", text):
        lines = [ln for ln in raw_block.strip().splitlines() if not ln.lstrip().startswith("#")]
        block = "\n".join(lines).strip()
        if not block or block.startswith("|"):
            continue
        units = lines if all(re.match(r"^\s*([-*]|\d+\.)\s", ln) for ln in lines) else [block]
        count += sum(1 for u in units if len(u) >= min_chars and not _CITATION.search(u))
    return count


def insert_after_first_section(body: str, section: str) -> str:
    """Place `section` after the first `## ` section of `body` (the executive summary)."""
    headings = [m.start() for m in re.finditer(r"(?m)^## ", body)]
    if len(headings) >= 2:
        cut = headings[1]
        return body[:cut].rstrip() + "\n\n" + section + "\n\n" + body[cut:]
    return body.rstrip() + "\n\n" + section
