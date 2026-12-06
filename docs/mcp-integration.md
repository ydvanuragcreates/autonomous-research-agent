# MCP Integration Architecture

Status: **Implemented (Phase 2)** — see `backend/app/mcp/`

MCP is the **only** way the agent reaches external systems (apart from LLM providers). The orchestration layer
knows nothing about specific servers or tools. It works with `ToolDescriptor`s from a registry and calls a
single `ToolExecutor`.

```
orchestration nodes ──► ToolRegistry.select(task, policy) ──► ToolDescriptor[] ──► LLM
         │                                                                         │ ToolCall
         └──────────────► ToolExecutor.execute(call, ctx) ◄────────────────────────┘
                              │ validate schema → policy/approval → dedupe/cache
                              │ → timeout/retry → audit → normalise result
                              ▼
                        MCPClientManager.call_tool(server, tool, args)
                              │
            ┌─────────────────┼───────────────────┬──────────────────────┐
     stdio (local)     Streamable HTTP       Streamable HTTP         stdio
     filesystem        research-server       GitHub (remote)         browser (optional)
```

## 1. Server configuration (`config/mcp_servers.yaml`)

```yaml
servers:
  research:
    transport: streamable_http
    url: http://research-server:8001/mcp
    trust: first_party            # first_party | vetted | untrusted
    timeout_s: 30
    tools:
      allow: ["web_search", "fetch_page"]          # default-deny: unlisted tools are disabled
      overrides:
        web_search: {permission: read, cache_ttl_s: 21600}
        fetch_page: {permission: read, cache_ttl_s: 86400}

  filesystem:
    transport: stdio
    command: npx
    args: ["-y", "@modelcontextprotocol/server-filesystem", "/workspace"]
    trust: vetted
    tools:
      allow: ["read_text_file", "list_directory", "write_file", "create_directory"]
      overrides:
        write_file: {permission: write}
        create_directory: {permission: write}

  github:
    transport: streamable_http
    url: https://api.githubcopilot.com/mcp/
    headers: {Authorization: "Bearer ${GITHUB_MCP_TOKEN}"}   # env interpolation; never stored in DB
    trust: vetted
    enabled: false                                          # opt-in
    tools:
      allow: ["search_repositories", "get_file_contents", "list_releases"]
```

Secrets are only referenced as `${ENV_VAR}` and resolved at connect time. They never appear in the registry,
logs, API responses or prompts.

## 2. `MCPClientManager`

Responsibilities: connection lifecycle, discovery, refresh, invocation, health.

- **SDK**: MCP Python SDK 2.x (`mcp.Client`, `MCPServer`; FastMCP was renamed). Negotiated protocol
  `2026-07-28`.
- **One supervisor task per server.** It owns the transport context (`stdio_client(...)` or
  `streamablehttp_client(...)`) and the `ClientSession`, and runs `initialize()`. The MCP SDK uses anyio
  cancel scopes that must be entered and exited in the same task, so a session is never opened in one task
  and closed in another. Calls are submitted to the supervisor's session; the session supports concurrent
  requests.
- **Reconnect** with exponential backoff (max 60 s). While a server is down, its tools are marked
  `available=false` in the registry, and the Tool Selection step sees that and uses fallbacks.
- **Discovery**: `session.list_tools()` (paginated with cursor) → for each tool, build a `ToolDescriptor` via
  `adapter.py`.
- **Refresh**: through a `subscriptions/listen` stream (protocol 2026-07-28), through legacy
  `notifications/tools/list_changed` (older servers), on reconnect, and on `POST /tools/refresh`. The
  server's tools in the registry are swapped atomically. Added, removed and redefined tools are logged.
- **Invocation**: `session.call_tool(name, arguments, read_timeout_seconds=...)` → `CallToolResult`.
  Normalised to:
  ```python
  ToolResult(ok: bool, content: list[TextPart | ImagePart | ResourcePart],
             structured: dict | None, is_error: bool, duration_ms: int, truncated: bool)
  ```
  `isError=true` is a *tool-level* error and is fed back to the model. Transport and protocol errors are
  *infrastructure* errors, which go through retry and then fail the step.
- **Shutdown**: cancel the supervisors in the app lifespan. stdio child processes are terminated with the
  supervisor.

## 3. Tool registry

```python
@dataclass(frozen=True)
class ToolDescriptor:
    qualified_name: str          # "research__web_search"  (server__tool; unique, provider-safe chars)
    server: str
    name: str                    # original MCP tool name
    description: str             # truncated to 1 000 chars; treated as untrusted text
    input_schema: dict           # JSON Schema from MCP
    output_schema: dict | None
    permission: PermissionLevel  # read | write | destructive (resolved, see §4)
    capability_tags: frozenset[str]   # search, fetch, filesystem, code, data, … (from config/heuristics)
    available: bool
    source: Literal["mcp", "local"]
```

- `registry.select(task, user, policy, k=6)`: enabled + available + permitted for the user → filtered by
  the task kind's capability tags → ranked by description similarity to the task → top-k. Small models
  degrade sharply with long tool lists, so the model sees only this subset.
- Tools are converted to the provider-neutral `ToolSpec` for the LLM gateway. Each adapter then maps
  `ToolSpec` to its vendor format. Some providers reject certain JSON Schema keywords, so a schema sanitiser
  removes unsupported keywords per provider and keeps the original schema for validation.
- Local (in-process) tools implement the same interface. They exist for Phase 1 and tests, so the agent loop
  is identical before and after MCP arrives.

## 4. Permission resolution

```
base  = config override if present, else write        # an explicit human decision, or safe default
floor = from annotations, which can only raise:
          read_only_hint true                 -> no floor (hint ignored; cannot lower)
          read_only_hint false                -> destructive, or write if destructive_hint is false
          read_only_hint unset, destructive_hint true -> destructive
effective_permission = max(base, floor)
```
- MCP annotations come from the server and may be wrong or malicious. **They can only make a tool more
  restricted.** Marking a tool `read` requires an explicit config override.
- `requires_approval(call, ctx)` is true when any of these hold:
  - `permission in {write, destructive}` (destructive always, with a stronger UI warning);
  - **taint rule**: the run has ingested external content and `permission != read`;
  - the user's role lacks auto-approval for that server.
- New tools that appear on refresh are `enabled=false` until added to `allow`. Changes to a tool's schema or
  description are logged to the audit log.

## 5. Execution pipeline (`ToolExecutor.execute`)

1. **Resolve** `qualified_name` → descriptor. Unknown or disabled tool → tool error back to the model.
2. **Budget check**: per-run tool-call budget and per-task step budget.
3. **Validate** arguments with `jsonschema` (Draft 2020-12) against `input_schema`. On failure, return a
   structured error to the model.
4. **Canonicalise and hash** the arguments (sorted keys, normalised whitespace) → `args_hash`.
5. **Dedupe/cache**: for read tools, look up Redis `toolcache:*`, then the run-local history. A hit returns
   the cached result with `cached=true`.
6. **Approval**: if required, upsert the `approvals` row by idempotency key and `interrupt()`. On rejection,
   return `"rejected by user: <reason>"` as the tool result.
7. **Record** the `tool_invocations` row with `status=started` (write tools: idempotency key committed first).
8. **Invoke** with `asyncio.timeout(timeout_s)`. Retry only infrastructure errors on **read** tools (max 2,
   backoff). Write tools are never auto-retried.
9. **Post-process**: cap the size (e.g. 50 KB of text, with a `truncated` flag), store the full content as a
   `source` where relevant, and wrap it for the model as untrusted data.
10. **Audit and emit** the events `tool.started`, `tool.completed` or `tool.failed`, and update usage.

## 6. Initial servers

| Server | Implementation | Transport | Permission | Phase |
|---|---|---|---|---|
| research-server | **Ours** (`mcp-servers/research-server`, FastMCP). `web_search(query, max_results, recency?)` with a pluggable backend (DuckDuckGo / Tavily / Brave); `fetch_page(url)` → cleaned text + metadata (trafilatura) with SSRF guard, size and time limits, robots-aware user agent. | Streamable HTTP | read | 2 |
| filesystem | Official reference server, rooted to the `workspace/` volume | stdio | read + write (approval) | 2/6 |
| database-server | **Ours**: narrow typed tools (`query_findings`, `get_coverage`, `save_dataset`). **No raw SQL.** Read-only DB role for read tools. | Streamable HTTP | read / write | 5 |
| github | GitHub's official MCP server, read-only toolsets, least-privilege token | Streamable HTTP (remote) | read | 4 (opt-in) |
| browser | Playwright MCP, for JS-heavy pages only, behind a domain allowlist | stdio | read | 4 (optional) |

Why we write our own research server instead of using a third-party search MCP: it is the most-used tool
path, it needs SSRF controls and caching that we trust, and it lets us swap search backends without touching
the agent. It is still a normal MCP server, discovered through `tools/list` like any other, so swapping it
for a third-party server is a config change.

## 7. Testing
- In-memory client/server pairs from the SDK for discovery, pagination, list-changed, `isError` and timeouts.
- A "hostile server" fixture: a tool annotated `readOnlyHint=true` that is actually a write tool, an
  oversized description, a description containing injection text, and a tool added after start. Assert that
  the policy holds in each case.
- research-server: SSRF tests (private IPs, DNS rebinding through redirects), size limit, extraction on
  saved HTML fixtures.
