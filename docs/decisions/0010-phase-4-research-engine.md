# ADR-0010: Phase 4 research engine: verified findings, coverage, and benchmarks

**Status:** Accepted · 2026-12-06

## Context
Phase 3 reports were fluent but untrustworthy. In a live run, the local model stated a wrong
implementation language and licence for Weaviate, citing search snippets. ADR-0002 set the direction:
present as fact only what can be checked against a source in code. Phase 4 implements that, plus the
benchmark harness that measures it (architecture §10 and §13).

## Decisions
- **Facts are extracted per page, then verified in code** (`app/research/`).
  - The extraction schema is built per task. `subject` and `attribute` are enums of the known
    entities and attributes, so constrained decoding cannot invent either.
  - A finding is verified only if all three checks pass:
    1. **Quote.** The quote is on the page (normalised; fuzzy alignment ≥ 90 with rapidfuzz). Quotes
       under 20 characters are rejected.
    2. **Value.** The value is stated in the quote: all of its numbers, and at least half of its words.
       This catches a real sentence paired with a value supplied from memory.
    3. **Subject.** The quote names the entity, or names no other known entity while the entity
       appears nearby or in the page title or host. This catches misattribution on comparison pages.
  - Statements of absence ("not specified", "other") are dropped, not counted as findings.
- **Source scoring is configurable** (`config/research.yaml`).
  - An entity's own domain or code-host organisation is primary for facts about that entity.
  - Domain rules cover reference, press and community sites, plus .gov and .edu.
  - Listicle-style paths take a penalty, and denied domains score 0.
- **A coverage matrix drives evaluation** for entity × attribute requests.
  - Each cell is `covered`, `weak`, `conflict` or `missing`.
  - Values are compared in code: units are normalised, plain numbers and money must match exactly,
    and other values are compared as token sets.
  - Gap tasks target missing cells first, then conflicts, then weak cells. Each cell is targeted at
    most once, and the LLM judge is not consulted.
  - Open-ended requests (no attributes) still use the LLM judge.
- **The report is built in code around LLM prose.**
  - The comparison table, source numbering, unverified-claims section, coverage and limitations are
    all generated in code.
  - The writer sees only verified findings, labelled `F1..Fn`. Its `[F#]` markers are mapped to
    sources. Bare `[n]` markers are removed, since the writer never saw source numbers, and
    paragraphs of substance without a citation are counted.
- **Page top-up.** If a research task read fewer than 2 pages, code fetches the best-ranked unread
  search results (the entity's own site first) through the same executor. Policy, budget, cache and
  audit all still apply.
- **Every key is required in structured-output schemas.** qwen2.5:3b omitted the optional `entities`
  key every time; Pydantic defaults still apply when validating.
- **Benchmarks** live in `evaluation/benchmarks/*.yaml` and run with `app.cli bench`.
  - Each benchmark has an objective plus must-find facts with accepted values.
  - Scoring reads what the report shows: correct, conflict, wrong or missing, with wrong counted
    separately.

## Results (qwen2.5:3b, ddgs search, 2026-12-06)

| Run | Benchmark | Correct | Wrong | Missing | Verified / extracted | Time |
|---|---|---|---|---|---|---|
| Before fixes | python-web-frameworks | 1 | 0 | 5 | 1/2 | 141 s |
| Before fixes | vector-databases | 0 | 0 | 6 | 0/1 (no entities: schema bug) | 63 s |
| After fixes | python-web-frameworks | 5 | **1** | 0 | 8/13 (62%) | 115 s |
| After fixes | vector-databases | 2 | 0 | 4 | 2/8 (25%) | 112 s |

The exit criterion is met: the benchmark tasks produce cited reports and report a quote-verification
rate. Across the four runs, 1 of 24 fact checks was wrong; the Phase 3 run stated several false
values as fact.

## Consequences and known limits
- **Verification proves the page says it, not that it answers the question.** The one wrong fact
  ("Django is licensed under CC BY-SA 3.0") is a verbatim, correctly attributed sentence from the
  Django trademark page, about website content, not the framework. Planned mitigations:
  - an attribute-relevance check (LLM judge or keyword rules per attribute);
  - preferring the entity's primary pages for the cell.
- **Search quality limits recall.** For the vector databases, ddgs returned forks, mirrors and
  pricing sites but never the official repositories, so the language facts were never on any page
  read. A keyed search backend (Tavily or Brave) is the main lever; it is still awaiting a decision.
- Wikipedia answered the research server's fetches with HTTP 403. The User-Agent and fetch policy need
  attention in Phase 6.
- The hosted profile is not benchmarked yet (no API key configured), so we can't yet separate pipeline
  limits from model limits.
- Page text lives only inside a task. Phase 5 persists sources and findings (architecture §8), which
  also enables re-verification and follow-up runs.
