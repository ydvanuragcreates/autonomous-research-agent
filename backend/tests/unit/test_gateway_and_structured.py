from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import BaseModel

from app.llm.errors import (
    AuthError,
    CapabilityError,
    ProviderNotConfiguredError,
    ProviderUnavailableError,
    StructuredOutputError,
)
from app.llm.structured import extract_json_object, generate_structured, strict_json_schema
from app.llm.types import Message, ToolSpec, Usage
from app.llm.usage import UsageTracker
from tests.fakes import ScriptedProvider, gateway_with, models_config, text

TOOL = ToolSpec(name="t", description="d", parameters={"type": "object", "properties": {}})


async def test_retries_retryable_errors_and_records_usage() -> None:
    provider = ScriptedProvider([ProviderUnavailableError("down"), text("ok")])
    usage = UsageTracker()
    resp = await gateway_with(provider).complete([Message.user("hi")], usage=usage, node="n")
    assert resp.text == "ok"
    assert len(provider.requests) == 2
    record = usage.records[0]
    assert record.attempts == 2
    # 10 in * $3/M + 5 out * $15/M
    assert record.cost_usd == Decimal(10 * 3 + 5 * 15) / Decimal(1_000_000)


async def test_does_not_retry_non_retryable_and_records_failure() -> None:
    provider = ScriptedProvider([AuthError("bad key")])
    usage = UsageTracker()
    with pytest.raises(AuthError):
        await gateway_with(provider).complete([Message.user("hi")], usage=usage)
    assert len(provider.requests) == 1
    assert usage.records[0].status == "error"


async def test_gives_up_after_max_attempts() -> None:
    provider = ScriptedProvider([ProviderUnavailableError("x")] * 3)
    with pytest.raises(ProviderUnavailableError):
        await gateway_with(provider).complete([Message.user("hi")])
    assert len(provider.requests) == 3


async def test_capability_and_configuration_checks() -> None:
    gw = gateway_with(ScriptedProvider([]))
    with pytest.raises(CapabilityError):
        await gw.complete([Message.user("x")], tools=[TOOL], profile="notools")
    with pytest.raises(ProviderNotConfiguredError):
        await gw.complete([Message.user("x")], profile="missing")


async def test_role_routing_and_request_params() -> None:
    provider = ScriptedProvider([text("ok")])
    gw = gateway_with(provider, roles={"classify": "notools"})
    await gw.complete([Message.user("x")], role="classify")
    assert provider.requests[0].model == "plain"


def test_unknown_price_is_none_not_zero() -> None:
    cfg = models_config()
    assert cfg.cost_usd("other", "model", Usage(input_tokens=1000)) is None
    usage = UsageTracker()
    from app.llm.usage import LLMCallRecord

    usage.record(LLMCallRecord(node="a", provider="p", model="m", cost_usd=None))
    assert usage.summary().cost_usd is None
    assert usage.summary().cost_complete is False


def test_invalid_config_references_rejected() -> None:
    with pytest.raises(ValueError, match="default_profile"):
        models_config(default_profile="nope")
    with pytest.raises(ValueError, match="role"):
        models_config(roles={"plan": "nope"})


class Item(BaseModel):
    name: str
    score: int


class Plan(BaseModel):
    items: list[Item]
    note: str | None = None


def test_strict_schema_inlines_refs_and_closes_objects() -> None:
    schema = strict_json_schema(Plan)
    assert "$defs" not in schema
    assert "$ref" not in str(schema)
    assert schema["additionalProperties"] is False
    assert schema["properties"]["items"]["items"]["additionalProperties"] is False


def test_extract_json_object() -> None:
    assert extract_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json_object('Sure! {"a": 2} hope that helps') == {"a": 2}
    assert extract_json_object("[1, 2]") is None
    assert extract_json_object("nothing") is None


async def test_generate_structured_repairs_once() -> None:
    provider = ScriptedProvider(
        [
            text('{"items": [{"name": "a", "score": "high"}]}'),
            text('{"items": [{"name": "a", "score": 3}]}'),
        ]
    )
    result = await generate_structured(gateway_with(provider), [Message.user("plan")], Plan)
    assert result == Plan(items=[Item(name="a", score=3)])
    repair_prompt = provider.requests[1].messages[-1].content
    assert "items.0.score" in repair_prompt
    assert provider.requests[0].response_schema is not None


async def test_generate_structured_raises_after_repairs() -> None:
    provider = ScriptedProvider([text("no json"), text("still none")])
    with pytest.raises(StructuredOutputError):
        await generate_structured(gateway_with(provider), [Message.user("plan")], Plan)
