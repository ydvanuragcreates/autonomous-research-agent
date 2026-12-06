# research-server

MCP server with two read-only tools:

- `web_search(query, max_results=5, time_range=None)`: ranked results (title, URL, snippet) from
  `ddgs` metasearch. No API key; rate-limited and unofficial.
- `fetch_page(url, max_chars=5000)`: main text and metadata (title, site, author, publication date)
  of a web page. SSRF-guarded, robots.txt-aware, size- and time-limited.

```bash
uv sync
uv run research-server                      # Streamable HTTP on http://127.0.0.1:8001/mcp
uv run research-server --transport stdio
uv run pytest                               # offline tests
uv run pytest -m live                       # hits the real internet
```

Environment: `RESEARCH_HOST`, `RESEARCH_PORT`, `RESEARCH_SEARCH_REGION` (us-en),
`RESEARCH_SEARCH_ENGINES` (auto), `RESEARCH_RESPECT_ROBOTS` (true),
`RESEARCH_ALLOW_PRIVATE_NETWORKS` (false; local testing only).
