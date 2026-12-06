"""Deterministic checks that an extracted finding is actually supported by the page it came from.

A finding is verified only if all of these hold:
1. **Quote**: the quote occurs in the page text (normalised; fuzzy alignment >= threshold, so smart quotes,
   whitespace and small OCR-like differences don't fail it). Quotes shorter than `min_quote_chars` are
   rejected: "Rust" would match almost any page.
2. **Value**: the extracted value is stated in the quote (its numbers exactly, most of its words).
   This catches a real quote paired with a value the model supplied from memory.
3. **Subject** (only when the subject is a known entity): the entity is named in the quote, near it in
   the page, or in the page title / host. This catches misattribution, e.g. a quote about one product
   recorded as a fact about another.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from rapidfuzz import fuzz

# Typographic quotes, dashes, no-break space and ellipsis -> ASCII (code points keep the source ASCII).
_TRANSLATE = str.maketrans(
    {
        0x2018: "'",
        0x2019: "'",
        0x201C: '"',
        0x201D: '"',
        0x2010: "-",
        0x2011: "-",
        0x2013: "-",
        0x2014: "-",
        0x00A0: " ",
        0x2026: "...",
    }
)
_TOKEN = re.compile(r"[a-z0-9]+(?:[.,][0-9]+)*")
_STOPWORDS = frozenset(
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
    }
)
_ALIASES = (("c++", " cpp "), ("c#", " csharp "), ("f#", " fsharp "), (".net", " dotnet "))


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_TRANSLATE).casefold()
    for raw, alias in _ALIASES:
        text = text.replace(raw, alias)
    return " ".join(text.split())


def tokens(text: str) -> list[str]:
    return [t.replace(",", "") for t in _TOKEN.findall(normalise(text))]


def _is_number(token: str) -> bool:
    return token.replace(".", "", 1).isdigit()


@dataclass(frozen=True)
class QuoteMatch:
    score: float
    start: int | None = None  # offsets in the normalised page text
    end: int | None = None

    def ok(self, threshold: float) -> bool:
        return self.score >= threshold


def match_quote(quote: str, page_norm: str, *, threshold: float) -> QuoteMatch:
    q = normalise(quote)
    if not q or not page_norm:
        return QuoteMatch(0.0)
    index = page_norm.find(q)
    if index >= 0:
        return QuoteMatch(100.0, index, index + len(q))
    alignment = fuzz.partial_ratio_alignment(q, page_norm, score_cutoff=threshold - 0.01)
    if alignment is None:
        return QuoteMatch(fuzz.partial_ratio(q, page_norm))
    return QuoteMatch(alignment.score, alignment.dest_start, alignment.dest_end)


def _word_match(word: str, pool: list[str]) -> bool:
    return any(
        word == t or (len(word) >= 4 and len(t) >= 4 and (t.startswith(word) or word.startswith(t)))
        for t in pool
    )


def value_grounded(value: str, quote: str) -> bool:
    """All numbers in the value appear in the quote, and at least half of its content words do."""
    v_norm, q_norm = normalise(value), normalise(quote)
    if v_norm and v_norm in q_norm:
        return True
    v_tokens, q_tokens = tokens(value), tokens(quote)
    if not v_tokens:
        return False
    numbers = [t for t in v_tokens if _is_number(t)]
    if any(n not in q_tokens for n in numbers):
        return False
    words = [t for t in v_tokens if not _is_number(t) and t not in _STOPWORDS]
    if not words:
        return bool(numbers)
    return sum(_word_match(w, q_tokens) for w in words) * 2 >= len(words)


def _names(text: str) -> set[str]:
    name = normalise(text)
    return {name, name.replace(" ", ""), name.replace(" ", "-")} if name else set()


def _mentions(haystack: str, names: set[str]) -> bool:
    return any(re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", haystack) for n in names)


def subject_grounded(
    subject: str,
    page_norm: str,
    match: QuoteMatch,
    *,
    window: int,
    context: str = "",
    quote: str = "",
    other_subjects: tuple[str, ...] = (),
) -> bool:
    """The quote names the subject; or it names no other known entity and the subject is named nearby
    (or in the page title/host). A quote that names a different entity but not this one is rejected,
    which is what catches misattribution on comparison pages that mention every entity."""
    names = _names(subject)
    if not names:
        return False
    quote_norm = normalise(quote)
    if _mentions(quote_norm, names):
        return True
    if any(
        _mentions(quote_norm, _names(other))
        for other in other_subjects
        if normalise(other) != normalise(subject)
    ):
        return False
    start = max((match.start or 0) - window, 0)
    end = (match.end or 0) + window
    nearby = page_norm[start:end] if match.start is not None else ""
    return _mentions(nearby, names) or _mentions(normalise(context), names)


@dataclass(frozen=True)
class Verification:
    quote_score: float
    quote_verified: bool
    value_grounded: bool
    subject_grounded: bool | None
    reason: str | None

    @property
    def verified(self) -> bool:
        return self.reason is None


def verify_finding(
    *,
    subject: str,
    value: str,
    quote: str,
    page_text: str,
    context: str,
    check_subject: bool,
    threshold: float,
    min_quote_chars: int,
    subject_window: int,
    other_subjects: tuple[str, ...] = (),
) -> Verification:
    page_norm = normalise(page_text)
    if len(normalise(quote)) < min_quote_chars:
        return Verification(0.0, False, False, None, "quote too short to verify")
    match = match_quote(quote, page_norm, threshold=threshold)
    quote_ok = match.ok(threshold)
    value_ok = value_grounded(value, quote)
    subject_ok = (
        subject_grounded(
            subject,
            page_norm,
            match,
            window=subject_window,
            context=context,
            quote=quote,
            other_subjects=other_subjects,
        )
        if check_subject
        else None
    )
    reason = None
    if not quote_ok:
        reason = f"quote not found in the page (best match {match.score:.0f}%)"
    elif not value_ok:
        reason = "value is not stated in the quote"
    elif subject_ok is False:
        reason = f"'{subject}' is not named near the quote"
    return Verification(round(match.score, 1), quote_ok, value_ok, subject_ok, reason)
