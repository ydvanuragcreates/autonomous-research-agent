# ADR-0002: Deterministic evidence pipeline around the LLM

**Status:** Proposed · 2026-12-05

## Context
The local model is 3B parameters, and all LLMs fabricate citations at some rate. The brief forbids
fabrication and requires traceable claims.

## Decision
- Findings are structured `(subject, attribute, value, claim, quote, source_id)`.
- Each quote is verified in code against the stored source text. Unverified findings are never presented as fact.
- Coverage, conflict detection on normalisable values, comparison tables, citation numbering and the gaps
  section are produced in code. The LLM writes prose and may only cite finding IDs, which are validated afterwards.

## Consequences
- Reports are less free-form, but every claim can be audited.
- Extraction quality caps report quality. It is measured directly through the quote-verification rate.
