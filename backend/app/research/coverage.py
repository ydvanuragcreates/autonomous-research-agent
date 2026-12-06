"""Coverage matrix (entities x attributes) and conflict detection over verified findings.

Values are compared in code:
- Quantities: numbers with a recognised unit are normalised (storage to bytes, durations to seconds,
  currency and percentages kept in their own dimension) and compared with 1 % tolerance.
- Other values: token sets. Two values agree if one's content words are contained in the other's
  ("Go" ~ "Go and C++") or they overlap by at least half (Jaccard); otherwise they conflict
  ("Apache 2.0" vs "BSD-3-Clause").

Free-text values that differ only in wording may be flagged as conflicts; that errs towards showing
both values to the reader rather than silently picking one.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from app.orchestration.state import CellStatus, Coverage, CoverageCell, Finding
from app.research.verification import normalise, tokens

_STORAGE = {
    "b": 1,
    "kb": 1e3,
    "mb": 1e6,
    "gb": 1e9,
    "tb": 1e12,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
}
_TIME = {
    "ms": 1e-3,
    "s": 1,
    "sec": 1,
    "second": 1,
    "seconds": 1,
    "min": 60,
    "minute": 60,
    "minutes": 60,
    "h": 3600,
    "hr": 3600,
    "hour": 3600,
    "hours": 3600,
    "day": 86400,
    "days": 86400,
}
_QUANTITY = re.compile(r"(?P<cur>[$€£])?\s*(?P<num>\d+(?:[.,]\d+)*)\s*(?P<unit>[a-z%]+)?")
_STOP = frozenset(
    {
        "the",
        "a",
        "an",
        "of",
        "and",
        "or",
        "in",
        "on",
        "for",
        "to",
        "with",
        "by",
        "is",
        "are",
        "per",
        "at",
        "as",
        "license",
        "licence",
        "licensed",
    }
)


def quantities(value: str) -> list[tuple[str, float]]:
    """(dimension, normalised amount) pairs found in a value."""
    found: list[tuple[str, float]] = []
    for m in _QUANTITY.finditer(normalise(value)):
        num = float(m.group("num").replace(",", ""))
        unit = (m.group("unit") or "").lower()
        if m.group("cur"):
            found.append((f"money{m.group('cur')}", num))
        elif unit in _STORAGE:
            found.append(("bytes", num * _STORAGE[unit]))
        elif unit in _TIME:
            found.append(("seconds", num * _TIME[unit]))
        elif unit == "%":
            found.append(("percent", num))
        else:
            found.append((f"number:{unit}", num))
    return found


_UNITS = frozenset(_STORAGE) | frozenset(_TIME)


def _content(value: str, *, without_quantities: bool = False) -> set[str]:
    words = {t for t in tokens(value) if t not in _STOP}
    if without_quantities:
        words = {t for t in words if t not in _UNITS and not t.replace(".", "", 1).isdigit()}
    return words


def compatible(a: str, b: str) -> bool:
    if normalise(a) == normalise(b):
        return True
    qa, qb = quantities(a), quantities(b)
    dims = {d for d, _ in qa} & {d for d, _ in qb}
    for dim in dims:
        va = [v for d, v in qa if d == dim]
        vb = [v for d, v in qb if d == dim]
        # Unit conversions get 1 % slack (rounding); plain numbers (years, counts) and money must match.
        tolerance = 0.0 if dim.startswith(("number:", "money")) else 0.01
        if not any(abs(x - y) <= tolerance * max(abs(x), abs(y)) for x in va for y in vb):
            return False
    # Quantities agree (or there are none): compare the remaining words ("per month" vs "per year").
    ta, tb = _content(a, without_quantities=bool(dims)), _content(b, without_quantities=bool(dims))
    if not ta or not tb:
        return bool(dims) or ta == tb
    if ta <= tb or tb <= ta:
        return True
    return len(ta & tb) / len(ta | tb) >= 0.5


def group_values(findings: list[Finding]) -> list[list[Finding]]:
    """Greedy clustering of findings into groups of mutually compatible values (best source first)."""
    groups: list[list[Finding]] = []
    for finding in sorted(findings, key=lambda f: -f.source_score):
        for group in groups:
            if compatible(group[0].value, finding.value):
                group.append(finding)
                break
        else:
            groups.append([finding])
    return groups


def _key(text: str) -> str:
    return normalise(text)


def build_coverage(
    subjects: Iterable[str], attributes: Iterable[str], findings: Iterable[Finding], *, min_score: float
) -> Coverage:
    subjects, attributes = list(dict.fromkeys(subjects)), list(dict.fromkeys(attributes))
    by_cell: dict[tuple[str, str], list[Finding]] = {}
    for f in findings:
        by_cell.setdefault((_key(f.subject), _key(f.attribute)), []).append(f)
    cells = []
    for subject in subjects:
        for attribute in attributes:
            found = by_cell.get((_key(subject), _key(attribute)), [])
            verified = [f for f in found if f.verified and f.source_score > 0]
            groups = group_values(verified)
            if not verified:
                status = CellStatus.MISSING
            elif len(groups) > 1:
                status = CellStatus.CONFLICT
            elif max(f.source_score for f in verified) >= min_score:
                status = CellStatus.COVERED
            else:
                status = CellStatus.WEAK
            cells.append(
                CoverageCell(
                    subject=subject,
                    attribute=attribute,
                    status=status,
                    finding_ids=[f.id for g in groups for f in g],
                    values=[g[0].value for g in groups],
                    unverified=len(found) - len(verified),
                )
            )
    return Coverage(subjects=subjects, attributes=attributes, cells=cells)


def verification_rate(findings: Iterable[Finding]) -> float | None:
    items = list(findings)
    return round(sum(f.verified for f in items) / len(items), 3) if items else None
