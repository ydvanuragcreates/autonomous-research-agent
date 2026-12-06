"""Research engine: URL canonicalisation, verification, scoring, coverage, conflicts, report building."""

from __future__ import annotations

from typing import Any

import pytest

from app.orchestration.state import CellStatus, Finding, Source, SourceType
from app.research.config import DomainRule, ResearchConfig, load_research_config
from app.research.coverage import build_coverage, compatible, quantities, verification_rate
from app.research.extraction import PageText, chunk_text, extract_findings, extraction_model
from app.research.report_builder import (
    SourceNumbering,
    comparison_table,
    convert_citations,
    insert_after_first_section,
    label_findings,
    strip_model_extras,
    uncited_units,
)
from app.research.scoring import SourceScorer, is_subject_primary
from app.research.urls import canonical_url, registrable_domain
from app.research.verification import match_quote, normalise, value_grounded, verify_finding
from tests.fakes import gateway_with
from tests.graph_fakes import FakeLLM

# ---- urls ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        (
            "HTTPS://WWW.Example.com:443/Path/?utm_source=x&b=2&a=1#frag",
            "https://www.example.com/Path?a=1&b=2",
        ),
        ("http://example.com", "http://example.com/"),
        ("https://example.com:8443/x/?fbclid=1", "https://example.com:8443/x"),
    ],
)
def test_canonical_url(raw: str, canonical: str) -> None:
    assert canonical_url(raw) == canonical


def test_registrable_domain() -> None:
    assert registrable_domain("https://docs.qdrant.tech/x") == "qdrant.tech"
    assert registrable_domain("https://www.bbc.co.uk/news") == "bbc.co.uk"


# ---- verification -------------------------------------------------------------------------------

PAGE = (
    "Weaviate is an open-source vector database. Weaviate is written in Go and is released under the "
    "BSD-3-Clause license.\n\nClient libraries are available for Python, JavaScript and Java.\n\n"
    "Unrelated section. Qdrant, by contrast, is written in Rust."
)


def verify(**overrides: Any) -> Any:
    args = {
        "subject": "Weaviate",
        "value": "Go",
        "quote": "Weaviate is written in Go and is released under the BSD-3-Clause license.",
        "page_text": PAGE,
        "context": "Weaviate docs https://weaviate.io",
        "check_subject": True,
        "threshold": 90.0,
        "min_quote_chars": 20,
        "subject_window": 200,
        "other_subjects": ("Weaviate", "Qdrant"),
    } | overrides
    return verify_finding(**args)


def test_exact_and_typographically_different_quotes_verify() -> None:
    assert verify().verified
    nb_hyphen = chr(0x2011)
    curly = verify(
        quote=f"Weaviate is written in  Go and is released under the BSD{nb_hyphen}3{nb_hyphen}Clause license"
    )
    assert curly.quote_score == 100 and curly.verified


def test_small_paraphrase_differences_still_match_but_inventions_do_not() -> None:
    near = verify(quote="Weaviate is written in Go and released under the BSD-3-Clause license.")
    assert near.verified and near.quote_score >= 90
    invented = verify(
        quote="Weaviate is implemented in JavaScript under the Apache 2.0 license.", value="JavaScript"
    )
    assert not invented.verified and "quote not found" in (invented.reason or "")


def test_real_quote_with_a_value_from_memory_is_rejected() -> None:
    # The live-run failure: a real sentence, but the extracted value is not what it says.
    result = verify(value="Apache 2.0")
    assert result.quote_verified and not result.value_grounded and not result.verified
    assert result.reason == "value is not stated in the quote"


def test_misattributed_subject_is_rejected() -> None:
    # The quote is about Qdrant; recording it as a fact about Weaviate must fail.
    result = verify(
        quote="Qdrant, by contrast, is written in Rust.",
        value="Rust",
        context="Some listicle https://blog.example",
    )
    assert result.quote_verified and result.subject_grounded is False and not result.verified
    # A quote that names no entity is accepted when the subject is named nearby or in the title.
    pronoun = verify(quote="Client libraries are available for Python, JavaScript and Java.", value="Python")
    assert pronoun.subject_grounded is True
    # ...but not when the subject appears nowhere near it.
    far = verify(
        quote="Client libraries are available for Python, JavaScript and Java.",
        value="Python",
        subject="Milvus",
        context="",
    )
    assert far.subject_grounded is False


def test_short_quotes_are_not_evidence() -> None:
    assert verify(quote="Go").reason == "quote too short to verify"


@pytest.mark.parametrize(
    ("value", "quote", "ok"),
    [
        ("$25 per month", "The Pro plan costs $25 per month.", True),
        ("$30 per month", "The Pro plan costs $25 per month.", False),
        ("Apache License 2.0", "Licensed under the Apache 2.0 license.", True),
        ("Go and C++", "Milvus is written in Go and C++.", True),
        ("C#", "The SDK targets C++ developers.", False),
        ("", "anything", False),
    ],
)
def test_value_grounding(value: str, quote: str, ok: bool) -> None:
    assert value_grounded(value, quote) is ok


def test_match_quote_offsets_point_into_the_page() -> None:
    page = normalise(PAGE)
    match = match_quote("client libraries are available for python", page, threshold=90)
    assert match.start is not None and page[match.start : match.end].startswith("client libraries")


# ---- scoring ------------------------------------------------------------------------------------

CONFIG = ResearchConfig(
    domain_rules=[
        DomainRule(domain="wikipedia.org", source_type=SourceType.REFERENCE, score=0.7),
        DomainRule(domain="github.com", source_type=SourceType.SECONDARY, score=0.55),
    ],
    deny_domains=["spam.example"],
)


@pytest.mark.parametrize(
    ("url", "subject", "expected"),
    [
        ("https://qdrant.tech/documentation/", "Qdrant", (SourceType.PRIMARY, 0.9)),
        ("https://github.com/qdrant/qdrant", "Qdrant", (SourceType.PRIMARY, 0.9)),
        ("https://github.com/someone/awesome-vectors", "Qdrant", (SourceType.SECONDARY, 0.55)),
        ("https://en.wikipedia.org/wiki/Milvus", "Milvus", (SourceType.REFERENCE, 0.7)),
        ("https://blog.example/top-10-vector-databases", "Qdrant", (SourceType.UNKNOWN, 0.35)),
        ("https://www.spam.example/x", "Qdrant", (SourceType.COMMUNITY, 0.0)),
        ("https://agency.gov/rules", None, (SourceType.PRIMARY, 0.9)),
    ],
)
def test_source_scoring(url: str, subject: str | None, expected: tuple[SourceType, float]) -> None:
    assert SourceScorer(CONFIG).classify(url, subject) == expected


def test_short_names_never_match_domains() -> None:
    assert not is_subject_primary("https://go.dev", "Go")  # too short to trust
    assert is_subject_primary("https://www.mongodb.com/atlas", "MongoDB")


def test_research_config_file_loads() -> None:
    from app.core.config import BACKEND_ROOT

    config = load_research_config(BACKEND_ROOT / "config" / "research.yaml")
    assert config.quote_match_threshold == 90 and any(
        r.domain == "wikipedia.org" for r in config.domain_rules
    )


# ---- coverage & conflicts -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ("Apache 2.0", "Apache License 2.0", True),
        ("Apache 2.0", "BSD-3-Clause", False),
        ("Go", "Go and C++", True),
        ("Rust", "Python", False),
        ("1 GB", "1024 MB", False),
        ("1 GB", "1000 MB", True),
        ("$25 per month", "$25/month", True),
        ("2018", "December 2018", True),
        ("2018", "2019", False),
    ],
)
def test_value_compatibility(a: str, b: str, same: bool) -> None:
    assert compatible(a, b) is same


def test_quantities_normalise_units() -> None:
    assert quantities("0.5 GB storage") == [("bytes", 5e8)]
    assert quantities("$19.99") == [("money$", 19.99)]


def finding(
    subject: str, attribute: str, value: str, *, score: float = 0.9, verified: bool = True, src: str = "s1"
) -> Finding:
    return Finding(
        id=Finding.make_id(src, subject, attribute, value),
        task_id="t",
        source_id=src,
        url=f"https://{src}.example/",
        subject=subject,
        attribute=attribute,
        value=value,
        claim=f"{subject} {attribute} is {value}.",
        quote=f"{subject} {attribute} is {value}.",
        quote_score=100 if verified else 40,
        quote_verified=verified,
        value_grounded=True,
        subject_grounded=True,
        verified=verified,
        reason=None if verified else "quote not found in the page",
        source_score=score,
    )


def test_coverage_statuses() -> None:
    findings = [
        finding("Qdrant", "license", "Apache 2.0"),
        finding("Qdrant", "license", "Apache License 2.0", src="s2", score=0.6),
        finding("Weaviate", "license", "BSD-3-Clause", src="s3"),
        finding("Weaviate", "license", "Apache 2.0", src="s4", score=0.4),
        finding("Qdrant", "language", "Rust", score=0.35),
        finding("Weaviate", "language", "JavaScript", verified=False),
    ]
    coverage = build_coverage(["Qdrant", "Weaviate"], ["license", "language"], findings, min_score=0.5)
    status = {(c.subject, c.attribute): c.status for c in coverage.cells}
    assert status == {
        ("Qdrant", "license"): CellStatus.COVERED,
        ("Qdrant", "language"): CellStatus.WEAK,
        ("Weaviate", "license"): CellStatus.CONFLICT,
        ("Weaviate", "language"): CellStatus.MISSING,  # the only finding is unverified
    }
    conflict = coverage.cell("Weaviate", "license")
    assert conflict is not None and conflict.values == ["BSD-3-Clause", "Apache 2.0"]  # best source first
    assert coverage.cell("Weaviate", "language").unverified == 1  # type: ignore[union-attr]
    assert coverage.ratio == 0.5
    assert verification_rate(findings) == round(5 / 6, 3)


def test_coverage_matching_ignores_case_and_spacing() -> None:
    coverage = build_coverage(
        ["Qdrant"], ["License"], [finding("qdrant", "license ", "Apache 2.0")], min_score=0.5
    )
    assert coverage.cells[0].status is CellStatus.COVERED


# ---- report building ----------------------------------------------------------------------------


def sources_for(findings: list[Finding]) -> dict[str, Source]:
    return {
        f.url: Source(id=f.source_id, url=f.url, title=f"Title {f.source_id}", kind="page") for f in findings
    }


def test_comparison_table_shows_values_conflicts_and_gaps() -> None:
    findings = [
        finding("Qdrant", "license", "Apache 2.0"),
        finding("Weaviate", "license", "BSD-3-Clause", src="s3"),
        finding("Weaviate", "license", "Apache 2.0", src="s4", score=0.4),
        finding("Weaviate", "language", "JavaScript", verified=False),
    ]
    coverage = build_coverage(["Qdrant", "Weaviate"], ["license", "language"], findings, min_score=0.5)
    numbering = SourceNumbering(sources_for(findings))
    table = comparison_table(coverage, {f.id: f for f in findings}, numbering)
    assert "| **Qdrant** | Apache 2.0 [1] | Not found in sources reviewed |" in table
    assert "BSD-3-Clause [2]; Apache 2.0 [3] (sources disagree)" in table
    assert "Not found in sources reviewed (1 unverified claim(s))" in table
    assert [sid for _, _, sid in numbering.entries()] == ["s1", "s3", "s4"]


def test_citation_conversion() -> None:
    findings = [finding("A", "x", "1 GB"), finding("B", "x", "2 GB", src="s2")]
    labelled = label_findings(findings)
    numbering = SourceNumbering(sources_for(findings))
    text, used, warnings = convert_citations(
        "A has 1 GB [F1]. B has 2 GB [F2][F2]. Both [F1, F2]. Made up [7]. Unknown [F9].", labelled, numbering
    )
    assert text == "A has 1 GB [1]. B has 2 GB [2]. Both [1][2]. Made up. Unknown."
    assert used == {"F1", "F2"}
    assert any("did not refer to a finding" in w for w in warnings) and any("F9" in w for w in warnings)


def test_labels_cover_only_verified_findings() -> None:
    labelled = label_findings(
        [finding("B", "x", "1"), finding("A", "x", "2", src="s2"), finding("C", "x", "3", verified=False)]
    )
    assert [(k, f.subject) for k, f in labelled.items()] == [("F1", "A"), ("F2", "B")]


def test_uncited_units_and_section_helpers() -> None:
    long = (
        "This sentence is long enough to count as a substantive claim about the products being compared here. "
        * 2
    )
    text = f"## Summary\n{long}\n\n## Analysis\n- {long} [1]\n- {long}\n\n| a | b |"
    assert uncited_units(text) == 2
    assert strip_model_extras("# Title\n## Summary\nok\n## References\n1. x\n## Conclusions\nend") == (
        "## Summary\nok\n## Conclusions\nend"
    )
    assert insert_after_first_section("## A\na\n## B\nb", "## T") == "## A\na\n\n## T\n\n## B\nb"
    assert insert_after_first_section("no headings", "## T") == "no headings\n\n## T"


# ---- extraction ---------------------------------------------------------------------------------


def test_chunking_respects_size_and_limit() -> None:
    text = "\n".join(f"paragraph {i} " + "x" * 50 for i in range(20))
    chunks = chunk_text(text, size=200, max_chunks=3)
    assert len(chunks) == 3 and all(len(c) <= 200 for c in chunks)
    assert chunk_text("y" * 450, size=200, max_chunks=5) == ["y" * 200, "y" * 200, "y" * 50]
    assert chunk_text("   ", 100, 2) == []


def test_extraction_schema_constrains_subjects_and_attributes() -> None:
    from app.llm.structured import strict_json_schema

    schema = strict_json_schema(extraction_model(["Qdrant", "Weaviate"], ["license"]))
    item = schema["properties"]["findings"]["items"]["properties"]
    assert item["subject"]["enum"] == ["Qdrant", "Weaviate"]
    assert item["attribute"]["enum"] == ["license", "other"]
    assert schema["properties"]["findings"]["maxItems"] == 8
    free = strict_json_schema(extraction_model([], []))["properties"]["findings"]["items"]["properties"]
    assert free["subject"]["type"] == "string" and "enum" not in free["subject"]


async def test_extract_findings_verifies_each_item() -> None:
    def extractor(request: Any) -> list[dict[str, str]]:
        return [
            {
                "subject": "Weaviate",
                "attribute": "language",
                "value": "Go",
                "claim": "c",
                "quote": "Weaviate is written in Go and is released under the BSD-3-Clause license.",
            },
            {
                "subject": "Weaviate",
                "attribute": "language",
                "value": "JavaScript",
                "claim": "c",
                "quote": "Weaviate is written in JavaScript.",
            },
        ]

    llm = FakeLLM(spec=[], plan=ValueError(), extract=extractor)  # type: ignore[arg-type]
    from app.llm.usage import UsageTracker

    outcome = await extract_findings(
        gateway_with(llm),  # type: ignore[arg-type]
        page=PageText(source_id="src_1", url="https://weaviate.io/docs", title="Weaviate docs", text=PAGE),
        task_id="t1",
        question="What language is Weaviate written in?",
        subjects=["Weaviate"],
        attributes=["language"],
        scorer=SourceScorer(CONFIG),
        config=ResearchConfig(),
        profile=None,
        usage=UsageTracker(),
    )
    good, bad = outcome.findings
    assert good.verified and good.source_type is SourceType.PRIMARY and good.source_score == 0.9
    assert not bad.verified and bad.reason and "quote not found" in bad.reason
    request = llm.calls_for(__import__("app.orchestration.prompts", fromlist=["x"]).EXTRACT_SYSTEM)[0]
    assert (
        "<page_text>" in request.messages[-1].content and "Subjects: Weaviate" in request.messages[-1].content
    )


@pytest.mark.parametrize(
    ("value", "non_fact"),
    [
        ("not specified", True),
        ("Not mentioned in the text.", True),
        ("unknown", True),
        ("N/A", True),
        ("Apache 2.0", False),
        ("None of the above licenses", True),
        ("Nonexistent API", False),
        ("other", True),
        ("Other", True),
        ("Other licenses apply", False),
    ],
)
def test_absence_is_not_a_finding(value: str, non_fact: bool) -> None:
    from app.research.extraction import is_non_fact

    assert is_non_fact(value) is non_fact


def test_candidates_rank_entity_sites_first() -> None:
    from app.orchestration.nodes.research import rank_candidates

    def src(url: str) -> Source:
        return Source(id=url, url=url, kind="search_result")

    sources = {
        u: src(u)
        for u in (
            "https://blog.example/top-10-dbs",
            "https://other.example/x",
            "https://github.com/qdrant/qdrant",
            "https://qdrant.tech/docs",
        )
    }
    ranked = rank_candidates(sources, {"https://qdrant.tech/docs": None}, ["Qdrant"], SourceScorer(CONFIG))  # type: ignore[dict-item]
    assert ranked == [
        "https://github.com/qdrant/qdrant",
        "https://other.example/x",
        "https://blog.example/top-10-dbs",
    ]


def test_structured_schemas_require_every_key() -> None:
    from app.llm.structured import strict_json_schema
    from app.orchestration.state import TaskSpec

    schema = strict_json_schema(TaskSpec)
    assert set(schema["required"]) == set(schema["properties"])  # small models skip optional keys
    assert TaskSpec.model_validate({"goal": "g"}).entities == []  # defaults still apply when validating
