"""Pluggable web-search backends.

`ddgs` is a key-less metasearch library (DuckDuckGo, Bing, Brave, Mojeek, Wikipedia, ... with fallback
between engines). It suits local development, but it scrapes public endpoints: rate-limited and unofficial. Keyed backends (Tavily, Brave, …) implement the same protocol when one is chosen.
"""

from __future__ import annotations

from typing import Literal, Protocol

import anyio
from pydantic import BaseModel

TimeRange = Literal["day", "week", "month", "year"]


class SearchError(Exception):
    pass


class SearchResult(BaseModel):
    rank: int
    title: str
    url: str
    snippet: str


class SearchBackend(Protocol):
    name: str

    async def search(
        self, query: str, max_results: int, time_range: TimeRange | None
    ) -> list[SearchResult]: ...


class DDGSBackend:
    name = "ddgs"

    def __init__(self, *, region: str = "us-en", engines: str = "auto", timeout_s: int = 10) -> None:
        self.region = region
        self.engines = engines  # "auto" or comma-separated, e.g. "duckduckgo,brave"
        self.timeout_s = timeout_s

    async def search(self, query: str, max_results: int, time_range: TimeRange | None) -> list[SearchResult]:
        from ddgs import DDGS
        from ddgs.exceptions import DDGSException

        def run() -> list[dict[str, str]]:
            return DDGS(timeout=self.timeout_s).text(
                query,
                region=self.region,
                safesearch="moderate",
                timelimit=time_range[0] if time_range else None,  # d / w / m / y
                max_results=max_results,
                backend=self.engines,
            )

        try:
            raw = await anyio.to_thread.run_sync(run)
        except DDGSException as exc:
            raise SearchError(f"Search failed: {exc}") from exc
        return normalise_results(raw, max_results)


def normalise_results(raw: list[dict[str, str]], max_results: int) -> list[SearchResult]:
    """Keep http(s) results only, drop duplicate URLs, renumber ranks."""
    seen: set[str] = set()
    results: list[SearchResult] = []
    for item in raw:
        url = str(item.get("href") or item.get("url") or "").strip()
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        results.append(
            SearchResult(
                rank=len(results) + 1,
                title=str(item.get("title") or "").strip(),
                url=url,
                snippet=str(item.get("body") or item.get("snippet") or "").strip(),
            )
        )
        if len(results) >= max_results:
            break
    return results
