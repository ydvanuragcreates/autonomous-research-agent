"""Main-content and metadata extraction from fetched pages."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any

import trafilatura

_WHITESPACE = re.compile(r"[ \t]+")
_BLANK_LINES = re.compile(r"\n{3,}")


@dataclass
class ExtractedContent:
    title: str | None
    author: str | None
    published_date: str | None
    site_name: str | None
    text: str
    content_hash: str


def _normalise(text: str) -> str:
    text = _WHITESPACE.sub(" ", text)
    return _BLANK_LINES.sub("\n\n", text).strip()


def extract_content(body: str, content_type: str, url: str) -> ExtractedContent:
    meta: dict[str, Any] = {}
    if content_type == "text/plain":
        text = body
    else:
        document = trafilatura.bare_extraction(
            body, url=url, with_metadata=True, include_comments=False, include_tables=True
        )
        meta = (
            document.as_dict()
            if document is not None and not isinstance(document, dict)
            else (document or {})
        )
        text = str(meta.get("text") or "")
    text = _normalise(text)
    return ExtractedContent(
        title=meta.get("title") or None,
        author=meta.get("author") or None,
        published_date=meta.get("date") or None,
        site_name=meta.get("sitename") or None,
        text=text,
        content_hash=hashlib.sha256(text.encode()).hexdigest(),
    )
