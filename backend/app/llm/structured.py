"""Schema-validated generation.

Strategy (independent of the provider):
1. Ask for schema-constrained output (Ollama `format`, Anthropic `output_config.format`, …).
2. Validate the result with Pydantic.
3. On failure, send the validation errors back once and ask for a corrected answer.
4. Otherwise raise `StructuredOutputError`, which callers handle explicitly.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

from pydantic import BaseModel, ValidationError

from app.llm.errors import StructuredOutputError
from app.llm.gateway import LLMGateway
from app.llm.types import Message
from app.llm.usage import UsageTracker

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def strict_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Pydantic JSON Schema with `$ref`s inlined and closed objects.

    Constrained decoders differ in their `$ref` support, and hosted structured-output APIs require
    `additionalProperties: false`; inlining and closing objects works everywhere.
    """
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def resolve(node: Any, seen: frozenset[str]) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                name = ref.removeprefix("#/$defs/")
                if name in seen:
                    raise ValueError(f"Recursive schema '{name}' is not supported")
                merged = {**copy.deepcopy(defs[name]), **{k: v for k, v in node.items() if k != "$ref"}}
                return resolve(merged, seen | {name})
            out = {k: resolve(v, seen) for k, v in node.items()}
            if out.get("type") == "object" and "properties" in out:
                out.setdefault("additionalProperties", False)
                # Every key required: constrained decoders let models skip optional keys, and small
                # models do (qwen2.5:3b omitted `entities` from TaskSpec every time). Defaults still
                # apply when validating, and nullable fields can still be null.
                out["required"] = list(out["properties"])
            return out
        if isinstance(node, list):
            return [resolve(v, seen) for v in node]
        return node

    result: dict[str, Any] = resolve(schema, frozenset())
    return result


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Best-effort recovery of a JSON object from model text (code fences, leading prose)."""
    cleaned = _FENCE.sub("", text.strip())
    try:
        value = json.loads(cleaned)
        return value if isinstance(value, dict) else None
    except ValueError:
        pass
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        value = json.loads(cleaned[start : end + 1])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


async def generate_structured[T: BaseModel](
    gateway: LLMGateway,
    messages: list[Message],
    schema: type[T],
    *,
    profile: str | None = None,
    role: str | None = None,
    usage: UsageTracker | None = None,
    node: str = "",
    max_repairs: int = 1,
) -> T:
    json_schema = strict_json_schema(schema)
    conversation = list(messages)
    last_error = ""

    for _attempt in range(max_repairs + 1):
        response = await gateway.complete(
            conversation,
            response_schema=json_schema,
            profile=profile,
            role=role,
            usage=usage,
            node=node,
        )
        data = response.structured if response.structured is not None else extract_json_object(response.text)
        if data is None:
            last_error = "Output was not a JSON object."
        else:
            try:
                return schema.model_validate(data)
            except ValidationError as exc:
                last_error = "; ".join(
                    f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}" for e in exc.errors()
                )
        conversation = [
            *conversation,
            Message.assistant(response.text),
            Message.user(
                f"Your previous output was invalid: {last_error}\n"
                "Return only a corrected JSON object that matches the schema."
            ),
        ]

    raise StructuredOutputError(
        f"Could not obtain valid {schema.__name__} after {max_repairs + 1} attempts: {last_error}"
    )
