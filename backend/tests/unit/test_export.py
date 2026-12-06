"""Phase 7: report export to HTML and PDF. The report text comes from web content: hostile input."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from app.reporting.export import ExportMeta, find_fonts, report_title, to_html, to_pdf
from tests.unit.test_runs import AUTH, client, poll  # noqa: F401 - `client` is a fixture

HOSTILE = """# Compare Acme and Globex — “2026”

## Executive summary
Acme costs **$10** [F1]. [source](https://acme.test/p) [click](javascript:alert(1)) [f](file:///etc/passwd)

<script>alert(1)</script><img src="https://evil.test/a.png" onerror="alert(2)">
![beacon](https://evil.test/pixel.png)

| Subject | Price |
|---|---|
| Globex | €11 |
"""

META = ExportMeta(run_id="r1", generated_at=datetime(2026, 12, 6, tzinfo=UTC), is_partial=True)


def body_of(document: str) -> str:
    return document.split("<body>", 1)[1]


def test_html_export_neutralises_untrusted_markup() -> None:
    document = to_html(HOSTILE, META)
    body = body_of(document)
    assert "<script" not in body and "&lt;script&gt;" in body
    assert "<img" not in body  # neither raw HTML images nor Markdown images are rendered
    assert 'href="javascript:' not in body and 'href="file:' not in body
    assert '<a href="https://acme.test/p" rel="noopener noreferrer nofollow">' in body
    assert "<table>" in body and "€11" in body
    assert "img-src 'none'" in document and "default-src 'none'" in document
    assert "This report is partial" in body
    assert "<title>Compare Acme and Globex — “2026”</title>" in document


def test_report_title() -> None:
    assert report_title("intro\n# The title\n## sub") == "The title"
    assert report_title("no heading") == "Research report"


@pytest.mark.parametrize("with_fonts", [True, False])
def test_pdf_export(with_fonts: bool) -> None:
    fonts = find_fonts() if with_fonts else None
    if with_fonts and fonts is None:
        pytest.skip("no Unicode TrueType font on this machine")
    pdf = to_pdf(HOSTILE, META, fonts=fonts)
    assert pdf.startswith(b"%PDF-") and len(pdf) > 1000
    assert b"evil.test/pixel" not in pdf or b"/URI" in pdf  # at most a link, never a fetched image
    assert b"/Subtype /Image" not in pdf


def test_report_download_formats(client: TestClient) -> None:  # noqa: F811
    run_id = client.post("/api/v1/runs", json={"objective": "Compare Acme and Globex"}, headers=AUTH).json()[
        "id"
    ]
    poll(client, run_id, {"completed"})
    expected = {"md": "text/markdown", "html": "text/html", "pdf": "application/pdf"}
    for fmt, media in expected.items():
        resp = client.get(f"/api/v1/runs/{run_id}/report?format={fmt}", headers=AUTH)
        assert resp.status_code == 200, fmt
        assert resp.headers["content-type"].startswith(media)
        assert resp.headers["content-disposition"].endswith(f'.{fmt}"')
        assert resp.headers["x-content-type-options"] == "nosniff"
    assert client.get(f"/api/v1/runs/{run_id}/report?format=pdf", headers=AUTH).content.startswith(b"%PDF-")
    assert client.get(f"/api/v1/runs/{run_id}/report?format=docx", headers=AUTH).status_code == 422
