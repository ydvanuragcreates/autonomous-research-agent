"""SSRF protection for outbound fetches.

The agent decides which URLs to fetch, and URLs come from untrusted search results and pages, so every
URL is treated as hostile:

1. Only http/https, no credentials in the URL, optional port allowlist.
2. The hostname is resolved and **every** resolved address must be publicly routable (blocks
   loopback, RFC 1918, link-local incl. cloud metadata 169.254.169.254, CGNAT, unique-local IPv6,
   IPv4-mapped IPv6 tricks, and numeric encodings like `0x7f.1`, which resolve to loopback).
3. After connecting, the peer address the socket actually connected to is checked again. This
   closes most of the DNS-rebinding window between resolution and connection.
4. Every redirect hop goes through the same checks (done by the fetcher).

Residual risk: with DNS rebinding the request line may reach an internal host before the peer
check aborts the read. Deployments should also apply network-level egress rules.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

Resolver = Callable[[str, int], Awaitable[list[str]]]


class BlockedURLError(ValueError):
    pass


@dataclass(frozen=True)
class NetworkPolicy:
    allow_private: bool = False  # only for local testing against private hosts
    allowed_ports: frozenset[int] | None = None  # None = any port


async def system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


def is_public_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])  # drop IPv6 zone id
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped or ip.sixtofour
        if mapped is not None:
            ip = mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


async def validate_url(url: str, policy: NetworkPolicy, resolver: Resolver = system_resolver) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise BlockedURLError(f"Only http(s) URLs are allowed, got '{parts.scheme or 'none'}'")
    if parts.username or parts.password:
        raise BlockedURLError("URLs with embedded credentials are not allowed")
    host = parts.hostname
    if not host:
        raise BlockedURLError("URL has no host")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as exc:
        raise BlockedURLError("Invalid port") from exc
    if policy.allowed_ports is not None and port not in policy.allowed_ports:
        raise BlockedURLError(f"Port {port} is not allowed")
    if policy.allow_private:
        return

    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        try:
            addresses = await resolver(host, port)
        except OSError as exc:
            raise BlockedURLError(f"Cannot resolve host '{host}'") from exc
    if not addresses:
        raise BlockedURLError(f"Host '{host}' did not resolve")
    blocked = [a for a in addresses if not is_public_address(a)]
    if blocked:
        raise BlockedURLError(f"Host '{host}' resolves to a non-public address ({blocked[0]})")


def check_peer(server_addr: object, policy: NetworkPolicy) -> None:
    """Validate the address the connection was actually made to (post-connect check)."""
    if policy.allow_private or server_addr is None:
        return
    host = server_addr[0] if isinstance(server_addr, tuple) and server_addr else server_addr
    if not is_public_address(str(host)):
        raise BlockedURLError(f"Connection was made to a non-public address ({host})")
