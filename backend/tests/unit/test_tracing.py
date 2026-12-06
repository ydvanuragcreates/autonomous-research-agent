"""LangSmith tracing: off by default; when on, runs are traced with redacted, shortened payloads."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from langsmith import Client
from pydantic import SecretStr

from app.core.config import Settings
from app.core.tracing import (
    MAX_TRACE_STRING,
    configure_tracing,
    redact_trace,
    set_tracing_client,
    tracing_enabled,
)
from tests.graph_fakes import FakeLLM
from tests.unit.test_graph import KNOWN, SUFFICIENT, TWO_PLUS_ANALYZE
from tests.unit.test_persistence import Backends


class RecordingClient(Client):
    """Keeps the runs it is given instead of sending them anywhere."""

    def __init__(self) -> None:
        super().__init__(
            api_url="http://127.0.0.1:9",
            api_key="test",
            auto_batch_tracing=False,
            hide_inputs=redact_trace,
            hide_outputs=redact_trace,
        )
        self.created: list[dict[str, Any]] = []
        self.updated: list[dict[str, Any]] = []

    def create_run(self, *args: Any, **kwargs: Any) -> None:  # type: ignore[override]
        # What the real client would send: its hide_inputs hook applied (private helper, same version).
        kwargs["inputs"] = self._hide_run_inputs(kwargs.get("inputs") or {})
        self.created.append(kwargs)

    def update_run(self, *args: Any, **kwargs: Any) -> None:  # type: ignore[override]
        self.updated.append(kwargs)


@pytest.fixture
def recorder() -> Iterator[RecordingClient]:
    client = RecordingClient()
    set_tracing_client(client, "test-project")
    yield client
    set_tracing_client(None)


def test_redaction_masks_secrets_and_shortens_text() -> None:
    out = redact_trace({"api_key": "sk-1", "nested": {"password": "p", "text": "x" * 10_000}, "n": 3})
    masked = "***redacted***"
    assert out["api_key"] == masked and out["nested"]["password"] == masked
    assert len(out["nested"]["text"]) < MAX_TRACE_STRING + 40 and out["n"] == 3


def test_tracing_is_off_unless_configured() -> None:
    assert configure_tracing(Settings(langsmith_tracing=False)) is False
    assert configure_tracing(Settings(langsmith_tracing=True, langsmith_api_key=None)) is False
    assert not tracing_enabled()
    assert configure_tracing(Settings(langsmith_tracing=True, langsmith_api_key=SecretStr("k"))) is True
    set_tracing_client(None)


async def test_a_run_is_traced_with_its_ids(recorder: RecordingClient) -> None:
    runs = Backends().executor(FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT]))
    record = await runs.wait((await runs.start("Compare Acme and Globex")).id, timeout=10)
    names = {r.get("name") for r in recorder.created}
    run_types = {r.get("run_type") for r in recorder.created}
    assert {"understand", "plan", "report"} <= names  # graph nodes
    assert {"llm", "tool"} <= run_types  # model and tool calls as child runs
    tagged = [
        r for r in recorder.created if (r.get("extra") or {}).get("metadata", {}).get("run_id") == record.id
    ]
    assert tagged, "runs should carry the run id as metadata"

    # Node inputs are the whole state (page-derived notes, findings): everything is cut to a preview.
    def longest(value: Any) -> int:
        if isinstance(value, dict):
            return max([longest(v) for v in value.values()] or [0])
        if isinstance(value, list):
            return max([longest(v) for v in value] or [0])
        return len(value) if isinstance(value, str) else 0

    assert max(longest(r.get("inputs")) for r in recorder.created) <= MAX_TRACE_STRING + 40
