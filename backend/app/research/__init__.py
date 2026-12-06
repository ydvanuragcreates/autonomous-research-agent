"""Research intelligence engine (architecture §10).

Pure, deterministic functions around the LLM: URL canonicalisation, source scoring, quote verification,
coverage and conflict analysis, and report building. Graph nodes call these; nothing here talks to a
provider except `extraction`, which goes through the gateway.
"""
