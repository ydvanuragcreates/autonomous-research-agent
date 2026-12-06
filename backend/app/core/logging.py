"""Structured logging with secret redaction.

Every log line is a structured event. Run-scoped context (run_id, which doubles as the trace id) is bound
through contextvars so it follows async tasks automatically. A redaction processor masks values whose
key looks sensitive, as a second line of defence: code should not log secrets in the first place.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Mapping, MutableMapping
from typing import Any

import structlog

# Whole-word key match: `api_key`, `access_token`, `client_secret` are redacted; `input_tokens` is not.
_SENSITIVE_KEY = re.compile(
    r"(^|[_-])(api[_-]?key|token|secret|password|passwd|authorization|cookie|credentials?)$",
    re.IGNORECASE,
)
_REDACTED = "***redacted***"


def _redact(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            k: (_REDACTED if isinstance(k, str) and _SENSITIVE_KEY.search(k) else _redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [_redact(v) for v in value]
    return value


def redact(value: Any) -> Any:
    """Copy of `value` with every value under a sensitive-looking key masked (nested mappings and lists).
    Used before tool arguments and audit details are persisted or traced."""
    return _redact(value)


def redact_processor(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    for key in list(event_dict.keys()):
        if _SENSITIVE_KEY.search(key) and key != "event":
            event_dict[key] = _REDACTED
        else:
            event_dict[key] = _redact(event_dict[key])
    return event_dict


def configure_logging(level: str = "INFO", fmt: str = "console") -> None:
    renderer: Any = (
        structlog.processors.JSONRenderer()
        if fmt == "json"
        else structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            redact_processor,
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping().get(level.upper(), logging.INFO)
        ),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)  # type: ignore[no-any-return]
