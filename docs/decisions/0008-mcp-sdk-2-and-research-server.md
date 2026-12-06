# ADR-0008: MCP SDK 2.x, change detection, and the research server

**Status:** Accepted · 2026-12-05

## Context
Phase 2 connects the agent to MCP servers. The installed MCP Python SDK is 2.3, which differs from 1.x:
`mcp.Client` is the high-level client, FastMCP became `MCPServer`, and protocol `2026-07-28` replaces
standing notification streams with `subscriptions/listen`.

## Decisions
- **Change detection**: subscribe with `client.listen(tools_list_changed=True)` when the negotiated
  protocol supports it; otherwise rely on the legacy `notifications/tools/list_changed` handler. Also
  refresh on reconnect and on demand. Verified: in-process tests add and remove tools at runtime and
  publish `ToolsListChanged`.
- **Permissions**: `max(config override or write, annotation floor)`. Annotations never lower a level.
  Observed in practice: the official filesystem server marks `write_file` destructive, so it resolves
  to `destructive` despite a `write` override.
- **Failure handling**: an unreachable server never blocks startup. Its tools are marked unavailable
  and the supervisor reconnects with exponential backoff (1 s to 60 s).
- **Research server**: our own MCP server (`mcp-servers/research-server`). Search uses `ddgs`, a
  key-less metasearch library. Fetching is SSRF-guarded (scheme, credentials, DNS resolution of every
  hop, post-connect peer check), respects robots.txt, and caps size and time.

## Consequences
- `ddgs` scrapes public endpoints and was observed to return "No results found" for every query after a
  burst of requests, recovering minutes later. It is fine for development but not for production. A
  keyed backend (Tavily or Brave) implements the same `SearchBackend` protocol once a provider and key
  are chosen.
- Residual SSRF risk under DNS rebinding: the request may reach an internal host before the peer check
  aborts the response. Deployments should add network-level egress rules (Phase 7).
- The research server's DNS-rebinding protection for its *own* HTTP endpoint (Host header checks) must
  be configured with the container hostname when deployed with Docker Compose (Phase 7).
