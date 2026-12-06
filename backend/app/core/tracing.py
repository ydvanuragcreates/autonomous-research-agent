"""Optional LangSmith tracing (architecture §12).

Off unless `LANGSMITH_TRACING=true` and `LANGSMITH_API_KEY` are set. When on:
- each run is traced inside `run_tracing()`: graph nodes are traced by LangGraph, and the model and tool
  calls are traced as child runs (`traced_llm_call`, `traced_tool_call`);
- every trace payload passes through `redact_trace` before it leaves the process: values under
  sensitive keys are masked and long strings (page text, prompts) are cut to a preview;
- metadata carries the run and session ids and the model profile, never user details.

When tracing is off, the wrappers call straight through.
"""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable, Iterator, Mapping
from typing import TYPE_CHECKING, Any

from app.core.logging import get_logger, redact

if TYPE_CHECKING:
    from langsmith import Client

    from app.core.config import Settings

log = get_logger(__name__)

MAX_TRACE_STRING = 2000
MAX_TRACE_ITEMS = 50

_client: Client | None = None
_project: str | None = None


def _shorten(value: Any, depth: int = 0) -> Any:
    if depth > 6:
        return "…"
    if isinstance(value, str):
        return (
            value if len(value) <= MAX_TRACE_STRING else value[:MAX_TRACE_STRING] + f"…[{len(value)} chars]"
        )
    if isinstance(value, Mapping):
        return {str(k): _shorten(v, depth + 1) for k, v in list(value.items())[:MAX_TRACE_ITEMS]}
    if isinstance(value, list | tuple | set | frozenset):
        items = [_shorten(v, depth + 1) for v in list(value)[:MAX_TRACE_ITEMS]]
        return items + ([f"…[{len(value)} items]"] if len(value) > MAX_TRACE_ITEMS else [])
    if hasattr(value, "model_dump"):
        try:
            return _shorten(value.model_dump(mode="json"), depth + 1)
        except Exception:  # an exotic object: describe it rather than fail the trace
            return type(value).__name__
    if isinstance(value, int | float | bool) or value is None:
        return value
    return str(value)[:200]


def redact_trace(payload: dict[str, Any]) -> dict[str, Any]:
    """Applied to every trace input and output: masks sensitive keys and shortens long strings."""
    shortened = _shorten(payload)
    redacted: dict[str, Any] = redact(shortened)
    return redacted


def configure_tracing(settings: Settings) -> bool:
    """Create the LangSmith client when tracing is enabled. Returns whether tracing is on."""
    global _client, _project
    _client, _project = None, None
    if not settings.langsmith_tracing:
        return False
    if settings.langsmith_api_key is None:
        log.warning("tracing.disabled", reason="LANGSMITH_TRACING is set but LANGSMITH_API_KEY is not")
        return False
    from langsmith import Client

    _client = Client(
        api_url=settings.langsmith_endpoint,
        api_key=settings.langsmith_api_key.get_secret_value(),
        hide_inputs=redact_trace,
        hide_outputs=redact_trace,
    )
    _project = settings.langsmith_project
    log.info("tracing.enabled", project=_project)
    return True


def set_tracing_client(client: Client | None, project: str | None = None) -> None:
    """For tests and embedding: use this client (or None to turn tracing off)."""
    global _client, _project
    _client, _project = client, project


def tracing_enabled() -> bool:
    return _client is not None


@contextlib.contextmanager
def run_tracing(*, run_id: str, session_id: str | None, profile: str | None) -> Iterator[None]:
    """Trace everything inside the block as one LangSmith trace tagged with the run's ids."""
    if _client is None:
        yield
        return
    from langsmith import tracing_context

    metadata = {"run_id": run_id, "session_id": session_id, "profile": profile or "default"}
    with tracing_context(
        enabled=True, client=_client, project_name=_project, metadata=metadata, tags=["research-run"]
    ):
        yield


async def traced_llm_call(
    call: Callable[[Any], Awaitable[Any]], request: Any, *, provider: str, model: str, node: str
) -> Any:
    if _client is None:
        return await call(request)
    from langsmith import traceable

    async def llm(request: Any) -> Any:
        return await call(request)

    wrapped = traceable(
        run_type="llm",
        name=node or "llm",
        metadata={"ls_provider": provider, "ls_model_name": model},
        process_inputs=lambda inputs: redact_trace(_llm_inputs(inputs.get("request"))),
        process_outputs=lambda output: redact_trace(_llm_output(output)),
    )(llm)
    return await wrapped(request)


async def traced_tool_call(call: Callable[[Any, Any], Awaitable[Any]], tool_call: Any, ctx: Any) -> Any:
    if _client is None:
        return await call(tool_call, ctx)
    from langsmith import traceable

    async def tool(tool_call: Any, ctx: Any) -> Any:
        return await call(tool_call, ctx)

    wrapped = traceable(
        run_type="tool",
        name=getattr(tool_call, "name", "tool"),
        metadata={"task_id": getattr(ctx, "task_id", None)},
        process_inputs=lambda inputs: redact_trace(
            {"arguments": getattr(inputs.get("tool_call"), "arguments", {})}
        ),
        process_outputs=lambda output: redact_trace(
            {"content": getattr(output, "content", ""), "is_error": getattr(output, "is_error", None)}
        ),
    )(tool)
    return await wrapped(tool_call, ctx)


def _llm_inputs(request: Any) -> dict[str, Any]:
    if request is None:
        return {}
    return {
        "messages": [
            {"role": str(getattr(m.role, "value", m.role)), "content": m.content}
            for m in getattr(request, "messages", [])
        ],
        "tools": [t.name for t in getattr(request, "tools", None) or []],
        "structured": getattr(request, "response_schema", None) is not None,
    }


def _llm_output(response: Any) -> dict[str, Any]:
    usage = getattr(response, "usage", None)
    return {
        "text": getattr(response, "text", ""),
        "tool_calls": [
            {"name": c.name, "arguments": c.arguments} for c in getattr(response, "tool_calls", [])
        ],
        "usage": {
            "input_tokens": getattr(usage, "input_tokens", 0),
            "output_tokens": getattr(usage, "output_tokens", 0),
        },
    }
