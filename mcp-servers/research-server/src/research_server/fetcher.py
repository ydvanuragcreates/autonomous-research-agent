"""Safe page fetching: SSRF checks on every hop, robots.txt, size/time/content-type limits."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from research_server.netguard import NetworkPolicy, Resolver, check_peer, system_resolver, validate_url

ALLOWED_CONTENT_TYPES = ("text/html", "application/xhtml+xml", "text/plain")


class FetchError(Exception):
    pass


@dataclass(frozen=True)
class FetchLimits:
    max_bytes: int = 3_000_000
    timeout_s: float = 20.0
    connect_timeout_s: float = 5.0
    max_redirects: int = 5


@dataclass
class FetchedPage:
    url: str
    final_url: str
    status: int
    content_type: str
    body: str
    truncated: bool = False
    redirects: list[str] = field(default_factory=list)


class PageFetcher:
    def __init__(
        self,
        *,
        policy: NetworkPolicy,
        limits: FetchLimits | None = None,
        user_agent: str = "ResearchAgentBot/0.1",
        respect_robots: bool = True,
        client: httpx.AsyncClient | None = None,
        resolver: Resolver = system_resolver,
    ) -> None:
        self.policy = policy
        self.limits = limits or FetchLimits()
        self.user_agent = user_agent
        self.respect_robots = respect_robots
        self.resolver = resolver
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(self.limits.timeout_s, connect=self.limits.connect_timeout_s),
            follow_redirects=False,  # redirects are followed manually so every hop is validated
            trust_env=False,  # never route through env-configured proxies
        )
        self._robots: dict[str, tuple[float, RobotFileParser | None]] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def fetch(self, url: str) -> FetchedPage:
        try:
            async with asyncio.timeout(self.limits.timeout_s):
                return await self._fetch(url)
        except TimeoutError as exc:
            raise FetchError(f"Timed out after {self.limits.timeout_s:.0f}s") from exc
        except httpx.HTTPError as exc:
            raise FetchError(f"Request failed: {type(exc).__name__}") from exc

    async def _fetch(self, url: str) -> FetchedPage:
        current = url
        redirects: list[str] = []
        for _ in range(self.limits.max_redirects + 1):
            await validate_url(current, self.policy, self.resolver)
            if self.respect_robots and not await self._robots_allowed(current):
                raise FetchError("Fetching this URL is disallowed by the site's robots.txt")

            async with self._client.stream("GET", current, headers=self._headers()) as response:
                self._check_peer(response)
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise FetchError("Redirect without Location header")
                    current = urljoin(current, location)
                    redirects.append(current)
                    continue
                if response.status_code >= 400:
                    raise FetchError(f"HTTP {response.status_code}")
                content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if content_type not in ALLOWED_CONTENT_TYPES:
                    raise FetchError(f"Unsupported content type '{content_type or 'unknown'}'")
                body, truncated = await self._read_capped(response)
                return FetchedPage(
                    url=url,
                    final_url=current,
                    status=response.status_code,
                    content_type=content_type,
                    body=body.decode(response.encoding or "utf-8", errors="replace"),
                    truncated=truncated,
                    redirects=redirects,
                )
        raise FetchError(f"More than {self.limits.max_redirects} redirects")

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9",
        }

    def _check_peer(self, response: httpx.Response) -> None:
        stream = response.extensions.get("network_stream")
        if stream is not None:
            check_peer(stream.get_extra_info("server_addr"), self.policy)

    async def _read_capped(self, response: httpx.Response) -> tuple[bytes, bool]:
        chunks: list[bytes] = []
        total = 0
        async for chunk in response.aiter_bytes():
            remaining = self.limits.max_bytes - total
            if len(chunk) >= remaining:
                chunks.append(chunk[:remaining])
                return b"".join(chunks), True
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks), False

    async def _robots_allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        cached = self._robots.get(origin)
        if cached is None or cached[0] < time.monotonic():
            parser = await self._load_robots(origin)
            self._robots[origin] = (time.monotonic() + 3600, parser)
        else:
            parser = cached[1]
        return True if parser is None else parser.can_fetch(self.user_agent, url)

    async def _load_robots(self, origin: str) -> RobotFileParser | None:
        robots_url = f"{origin}/robots.txt"
        try:
            await validate_url(robots_url, self.policy, self.resolver)
            async with self._client.stream("GET", robots_url, headers=self._headers()) as response:
                self._check_peer(response)
                if response.status_code != 200:
                    return None  # missing robots.txt (or a redirect) means no restrictions
                body, _ = await self._read_capped(response)
        except (httpx.HTTPError, OSError):
            return None
        parser = RobotFileParser()
        parser.parse(body.decode("utf-8", errors="replace").splitlines())
        return parser
