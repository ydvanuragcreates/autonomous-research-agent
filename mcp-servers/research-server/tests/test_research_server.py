from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from mcp import Client

from research_server.extraction import extract_content
from research_server.fetcher import FetchError, FetchLimits, PageFetcher
from research_server.netguard import (
    BlockedURLError,
    NetworkPolicy,
    check_peer,
    is_public_address,
    validate_url,
)
from research_server.search import SearchError, SearchResult, normalise_results
from research_server.server import ServerSettings, build_server

PUBLIC_IP = "93.184.216.34"
DNS = {
    "public.example": [PUBLIC_IP],
    "www.public.example": [PUBLIC_IP],
    "internal.corp": ["10.0.0.5"],
    "mixed.example": [PUBLIC_IP, "127.0.0.1"],
    "metadata.example": ["169.254.169.254"],
}


async def fake_resolver(host: str, port: int) -> list[str]:
    if host not in DNS:
        raise OSError("NXDOMAIN")
    return DNS[host]


ARTICLE = (
    "<html><head><title>AI Recruiting Report</title><meta name='author' content='Jane Doe'>"
    "<meta property='article:published_time' content='2026-03-01'></head><body><nav>Home | About</nav>"
    "<article><h1>AI Recruiting Report</h1>"
    + "".join(
        f"<p>HireCo offers automated candidate screening for enterprise teams, finding {i}.</p>"
        for i in range(12)
    )
    + "</article><footer>Copyright</footer></body></html>"
)


# ---- network guard ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "192.168.0.1",
        "172.16.5.5",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",  # noqa: S104 - test data, not a bind address
        "::1",
        "fd00::1",
        "fe80::1",
        "::ffff:127.0.0.1",
        "224.0.0.1",
        "not-an-ip",
    ],
)
def test_non_public_addresses(address: str) -> None:
    assert not is_public_address(address)


def test_public_addresses() -> None:
    assert is_public_address(PUBLIC_IP)
    assert is_public_address("2606:4700:10::6814:179a")


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("file:///etc/passwd", "http"),
        ("ftp://public.example/x", "http"),
        ("http://user:pw@public.example/", "credentials"),
        ("http://127.0.0.1/admin", "non-public"),
        ("http://[::1]:8080/", "non-public"),
        ("http://internal.corp/", "non-public"),
        ("http://mixed.example/", "non-public"),  # any private answer blocks
        ("http://metadata.example/latest/meta-data", "non-public"),
        ("http://nxdomain.example/", "resolve"),
        ("http:///nohost", "no host"),
    ],
)
async def test_validate_url_blocks(url: str, reason: str) -> None:
    with pytest.raises(BlockedURLError, match=reason):
        await validate_url(url, NetworkPolicy(), fake_resolver)


async def test_validate_url_allows_public_and_respects_ports() -> None:
    await validate_url("https://public.example/page", NetworkPolicy(), fake_resolver)
    with pytest.raises(BlockedURLError, match="Port"):
        await validate_url(
            "http://public.example:6379/", NetworkPolicy(allowed_ports=frozenset({80, 443})), fake_resolver
        )


def test_peer_check() -> None:
    check_peer((PUBLIC_IP, 443), NetworkPolicy())
    with pytest.raises(BlockedURLError):
        check_peer(("10.0.0.5", 443), NetworkPolicy())
    check_peer(("10.0.0.5", 443), NetworkPolicy(allow_private=True))


# ---- fetcher ----------------------------------------------------------------------------------


def fetcher_for(handler: Any, **kw: Any) -> tuple[PageFetcher, list[str]]:
    seen: list[str] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return handler(request)  # type: ignore[no-any-return]

    client = httpx.AsyncClient(transport=httpx.MockTransport(wrapped), follow_redirects=False)
    kw.setdefault("respect_robots", False)
    return PageFetcher(policy=NetworkPolicy(), client=client, resolver=fake_resolver, **kw), seen


def html(body: str, status: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(status, text=body, headers={"content-type": "text/html; charset=utf-8", **headers})


async def test_fetch_follows_validated_redirects() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "public.example":
            return httpx.Response(301, headers={"location": "https://www.public.example/final"})
        return html(ARTICLE)

    fetcher, _ = fetcher_for(handler)
    page = await fetcher.fetch("http://public.example/start")
    assert page.final_url == "https://www.public.example/final"
    assert page.redirects == ["https://www.public.example/final"]
    assert "HireCo" in page.body


async def test_redirect_to_internal_host_is_blocked() -> None:
    fetcher, seen = fetcher_for(
        lambda r: httpx.Response(302, headers={"location": "http://internal.corp/secrets"})
    )
    with pytest.raises(BlockedURLError):
        await fetcher.fetch("http://public.example/")
    assert seen == ["http://public.example/"]  # internal host never contacted


async def test_redirect_loop_and_errors() -> None:
    fetcher, _ = fetcher_for(
        lambda r: httpx.Response(302, headers={"location": "/again"}), limits=FetchLimits(max_redirects=2)
    )
    with pytest.raises(FetchError, match="redirects"):
        await fetcher.fetch("http://public.example/")

    fetcher, _ = fetcher_for(lambda r: html("gone", status=404))
    with pytest.raises(FetchError, match="404"):
        await fetcher.fetch("http://public.example/")

    fetcher, _ = fetcher_for(
        lambda r: httpx.Response(200, content=b"%PDF", headers={"content-type": "application/pdf"})
    )
    with pytest.raises(FetchError, match="content type"):
        await fetcher.fetch("http://public.example/doc.pdf")


async def test_body_size_is_capped() -> None:
    fetcher, _ = fetcher_for(lambda r: html("x" * 5000), limits=FetchLimits(max_bytes=1000))
    page = await fetcher.fetch("http://public.example/")
    assert page.truncated and len(page.body) == 1000


async def test_robots_txt_is_respected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(
                200, text="User-agent: *\nDisallow: /private/\n", headers={"content-type": "text/plain"}
            )
        return html(ARTICLE)

    fetcher, seen = fetcher_for(handler, respect_robots=True)
    await fetcher.fetch("http://public.example/public/page")
    with pytest.raises(FetchError, match="robots"):
        await fetcher.fetch("http://public.example/private/page")
    assert seen.count("http://public.example/robots.txt") == 1  # cached per origin


# ---- extraction & search ----------------------------------------------------------------------


def test_extraction_drops_boilerplate_and_reads_metadata() -> None:
    content = extract_content(ARTICLE, "text/html", "https://public.example/a")
    assert content.title == "AI Recruiting Report"
    assert content.author == "Jane Doe"
    assert content.published_date == "2026-03-01"
    assert "HireCo offers automated candidate screening" in content.text
    assert "Home | About" not in content.text
    assert len(content.content_hash) == 64


def test_search_normalisation() -> None:
    raw = [
        {"title": "A", "href": "https://a.example", "body": "first"},
        {"title": "dup", "href": "https://a.example", "body": "dup"},
        {"title": "bad", "href": "javascript:alert(1)", "body": ""},
        {"title": "B", "href": "https://b.example", "body": "second"},
        {"title": "C", "href": "https://c.example", "body": "third"},
    ]
    results = normalise_results(raw, max_results=2)
    assert [(r.rank, r.url) for r in results] == [(1, "https://a.example"), (2, "https://b.example")]


# ---- MCP server (in-process client) -----------------------------------------------------------


class FakeSearch:
    name = "fake"

    def __init__(self, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    async def search(self, query: str, max_results: int, time_range: str | None) -> list[SearchResult]:
        self.calls += 1
        if self.fail:
            raise SearchError("rate limited")
        return [SearchResult(rank=1, title="HireCo", url="https://public.example/", snippet=f"about {query}")]


async def test_tools_via_mcp_client() -> None:
    search = FakeSearch()
    fetcher, seen = fetcher_for(lambda r: html(ARTICLE))
    server = build_server(ServerSettings(), search_backend=search, fetcher=fetcher)

    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == {"web_search", "fetch_page"}
        assert tools["web_search"].annotations is not None and tools["web_search"].annotations.read_only_hint

        r1 = await client.call_tool("web_search", {"query": "ai recruiting"})
        r2 = await client.call_tool("web_search", {"query": "AI recruiting "})
        assert not r1.is_error
        assert r1.structured_content is not None
        assert r1.structured_content["results"][0]["url"] == "https://public.example/"
        assert search.calls == 1 and r2.structured_content == r1.structured_content  # cached

        page = await client.call_tool("fetch_page", {"url": "https://public.example/a", "max_chars": 500})
        assert not page.is_error and page.structured_content is not None
        assert page.structured_content["text_truncated"] is True
        assert len(page.structured_content["text"]) == 500
        assert json.loads(page.content[0].text)["title"] == "AI Recruiting Report"  # type: ignore[union-attr]
        await client.call_tool("fetch_page", {"url": "https://public.example/a", "max_chars": 5000})
        assert seen.count("https://public.example/a") == 1  # page cache

        blocked = await client.call_tool("fetch_page", {"url": "http://internal.corp/admin"})
        assert blocked.is_error
        assert "non-public" in blocked.content[0].text  # type: ignore[union-attr]

        invalid = await client.call_tool("web_search", {"query": "x", "max_results": 50})
        assert invalid.is_error


async def test_search_errors_surface_as_tool_errors() -> None:
    server = build_server(
        ServerSettings(), search_backend=FakeSearch(fail=True), fetcher=fetcher_for(lambda r: html(""))[0]
    )
    async with Client(server) as client:
        result = await client.call_tool("web_search", {"query": "x"})
    assert result.is_error and "rate limited" in result.content[0].text  # type: ignore[union-attr]


@pytest.mark.live
async def test_live_search_and_fetch() -> None:
    server = build_server(ServerSettings())
    async with Client(server) as client:
        search = await client.call_tool(
            "web_search", {"query": "Model Context Protocol specification", "max_results": 3}
        )
        assert not search.is_error, search.content
        assert search.structured_content is not None
        page = await client.call_tool("fetch_page", {"url": "https://example.com/"})
        assert not page.is_error, page.content
