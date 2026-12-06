"""Provider-neutral LLM types.

Every provider adapter translates to and from these types. Nothing outside `app.llm.providers`
should ever see a vendor-specific message, tool-call, or usage format.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


class Role(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class ToolCall(BaseModel):
    """A tool invocation requested by the model."""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    # Set when the provider returned arguments that were not a JSON object. The executor reports
    # this back to the model instead of invoking the tool with guessed arguments.
    arguments_error: str | None = None


class Message(BaseModel):
    role: Role
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)  # assistant only
    tool_call_id: str | None = None  # tool only
    name: str | None = None  # tool only: the tool's name
    is_error: bool = False  # tool only

    @classmethod
    def system(cls, content: str) -> Message:
        return cls(role=Role.SYSTEM, content=content)

    @classmethod
    def user(cls, content: str) -> Message:
        return cls(role=Role.USER, content=content)

    @classmethod
    def assistant(cls, content: str = "", tool_calls: list[ToolCall] | None = None) -> Message:
        return cls(role=Role.ASSISTANT, content=content, tool_calls=tool_calls or [])

    @classmethod
    def tool(cls, call: ToolCall, content: str, *, is_error: bool = False) -> Message:
        return cls(role=Role.TOOL, content=content, tool_call_id=call.id, name=call.name, is_error=is_error)


class ToolSpec(BaseModel):
    """A tool as presented to the model."""

    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema (object)


class ModelCapabilities(BaseModel):
    tools: bool = True
    json_schema: bool = True
    context_window: int = 8192


class StopReason(StrEnum):
    END = "end"
    TOOL_USE = "tool_use"
    MAX_TOKENS = "max_tokens"
    REFUSAL = "refusal"
    OTHER = "other"


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cached_input_tokens=self.cached_input_tokens + other.cached_input_tokens,
        )


class LLMRequest(BaseModel):
    model: str
    messages: list[Message]
    tools: list[ToolSpec] | None = None
    tool_choice: Literal["auto", "none"] = "auto"
    response_schema: dict[str, Any] | None = None  # JSON Schema for structured output
    temperature: float | None = None
    max_tokens: int | None = None
    timeout_s: float = 120.0
    # Provider-specific options from the model profile (e.g. Ollama num_ctx, Anthropic effort).
    options: dict[str, Any] = Field(default_factory=dict)


class LLMResponse(BaseModel):
    text: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    stop_reason: StopReason
    usage: Usage = Field(default_factory=Usage)
    provider: str
    model: str
    latency_ms: int = 0
    # Parsed JSON object when structured output was requested and the provider returned valid JSON.
    structured: dict[str, Any] | None = None
