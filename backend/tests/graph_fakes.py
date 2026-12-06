"""Test doubles for the research graph: a request-aware fake LLM and fake web tools."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel

from app.llm.errors import LLMError
from app.llm.types import LLMRequest, LLMResponse, Role, StopReason, ToolCall, Usage
from app.orchestration import prompts
from app.tools.base import PermissionLevel, ToolDescriptor, ToolHandle, ToolResult
from app.tools.registry import ToolRegistry

URL = re.compile(r"https://[^\s\"'<>)\]]+")
FACT_SENTENCE = re.compile(r"([A-Z]\w*(?: [A-Z]\w*)*) (\w+) is ([^.]+)\.")

# Facts the fake web knows. A fetched page states the facts of every subject named in its URL.
DEFAULT_FACTS: dict[str, dict[str, str]] = {
    "Acme": {"pricing": "$10 per month", "features": "SSO and audit logs"},
    "Globex": {"pricing": "$12 per month", "features": "SSO"},
}


def reply(
    text: str = "", tool_calls: list[ToolCall] | None = None, structured: dict[str, Any] | None = None
) -> LLMResponse:
    return LLMResponse(
        text=text,
        tool_calls=tool_calls or [],
        stop_reason=StopReason.TOOL_USE if tool_calls else StopReason.END,
        usage=Usage(input_tokens=100, output_tokens=20),
        provider="scripted",
        model="scripted-model",
        structured=structured,
    )


def as_structured(model: BaseModel) -> LLMResponse:
    data = model.model_dump(mode="json")
    return reply(json.dumps(data), structured=data)


def task_question(request: LLMRequest) -> str:
    for message in request.messages:
        if message.role is Role.USER and "Your task:" in message.content:
            return message.content.split("Your task:", 1)[1].splitlines()[0].strip()
    return ""


def standard_research(request: LLMRequest) -> LLMResponse:
    """search → fetch first result → findings citing the fetched URL."""
    tool_msgs = [m for m in request.messages if m.role is Role.TOOL]
    question = task_question(request)
    if not tool_msgs:
        return reply(tool_calls=[ToolCall(id="s", name="web__search", arguments={"query": question})])
    fetched = [m for m in tool_msgs if m.name == "web__fetch"]
    if not fetched:
        url = URL.findall(tool_msgs[-1].content)[0]
        return reply(tool_calls=[ToolCall(id="f", name="web__fetch", arguments={"url": url})])
    url = URL.findall(fetched[-1].content)[0]
    return reply(f"- Finding about {question} ({url})")


def snippet_only_research(request: LLMRequest) -> LLMResponse:
    """search, then always answer from the snippet (ignores the evidence nudge)."""
    tool_msgs = [m for m in request.messages if m.role is Role.TOOL]
    if not tool_msgs:
        return reply(
            tool_calls=[ToolCall(id="s", name="web__search", arguments={"query": task_question(request)})]
        )
    url = URL.findall(tool_msgs[-1].content)[0]
    return reply(f"- Snippet says something ({url})")


class FakeLLM:
    name = "scripted"

    def __init__(
        self,
        *,
        spec: BaseModel | list[BaseModel],
        plan: BaseModel | Exception,
        verdicts: list[BaseModel] | None = None,
        entities: BaseModel | None = None,
        research: Callable[[LLMRequest], Any] = standard_research,
        extract: Callable[[LLMRequest], list[dict[str, str]]] | None = None,
        report: str = "## Executive summary\nAll good [F1].\n\n## Analysis\nDetails [F2].\n\n## Conclusions\nDone [F1].",
        actions: Callable[[LLMRequest], LLMResponse] | None = None,
    ) -> None:
        self.specs = spec if isinstance(spec, list) else [spec]
        self.plan = plan
        self.verdicts = list(verdicts or [])
        self.entities = entities
        self.research = research
        self.extract = extract or sentence_extract
        self.report_text = report
        self.actions = actions
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        await asyncio.sleep(0)  # yield so parallel branches genuinely interleave
        self.requests.append(request)
        title = (request.response_schema or {}).get("title")
        if title == "TaskSpec":
            return as_structured(self.specs.pop(0) if len(self.specs) > 1 else self.specs[0])
        if title == "PlanOutput":
            if isinstance(self.plan, Exception):
                return reply("not json at all")
            return as_structured(self.plan)
        if title == "DiscoveredEntities":
            assert self.entities is not None
            return as_structured(self.entities)
        if title == "EvaluationVerdict":
            return as_structured(self.verdicts.pop(0))
        if title == "ExtractedFindings":
            data = {"findings": self.extract(request)}
            return reply(json.dumps(data), structured=data)
        system = request.messages[0].content
        if system == prompts.RESEARCH_SYSTEM:
            outcome = self.research(request)
            return await outcome if inspect.isawaitable(outcome) else outcome
        if system == prompts.ANALYZE_SYSTEM:
            return reply("- Comparison of the findings")
        if system == prompts.REPORT_SYSTEM:
            return reply(self.report_text)
        if system == prompts.ACTION_SYSTEM:
            assert self.actions is not None, "unexpected action proposal request"
            return self.actions(request)
        raise AssertionError(f"unexpected request: {system[:80]}")

    def calls_for(self, system: str) -> list[LLMRequest]:
        return [r for r in self.requests if r.messages and r.messages[0].content == system]

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None


def listed(request: LLMRequest, label: str) -> list[str]:
    for line in request.messages[-1].content.splitlines():
        if line.startswith(f"{label}: "):
            return [x.strip() for x in line.split(": ", 1)[1].split(",")]
    return []


def page_text(request: LLMRequest) -> str:
    content = request.messages[-1].content
    return content.split("<page_text>", 1)[1].split("</page_text>", 1)[0] if "<page_text>" in content else ""


def sentence_extract(request: LLMRequest) -> list[dict[str, str]]:
    """Reads back sentences of the form "<Subject> <attribute> is <value>." from the page text."""
    subjects, attributes = listed(request, "Subjects"), listed(request, "Attributes")
    found = []
    for m in FACT_SENTENCE.finditer(page_text(request)):
        subject, attribute, value = m.group(1), m.group(2), m.group(3)
        if (not subjects or subject in subjects) and (not attributes or attribute in attributes):
            found.append(
                {
                    "subject": subject,
                    "attribute": attribute,
                    "value": value,
                    "claim": m.group(0),
                    "quote": m.group(0),
                }
            )
    return found


class FailingResearch:
    """Fails research for questions containing `fail_on` for the first `times` attempts."""

    def __init__(self, fail_on: str, times: int = 1) -> None:
        self.fail_on = fail_on
        self.remaining = times

    def __call__(self, request: LLMRequest) -> LLMResponse:
        if self.fail_on in task_question(request) and self.remaining > 0:
            if not [m for m in request.messages if m.role is Role.TOOL]:
                self.remaining -= 1
                raise LLMError("model exploded")
        return standard_research(request)


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40]


def web_tools(
    registry: ToolRegistry, facts: dict[str, dict[str, str]] | None = None, page_extra: str = ""
) -> None:
    """Fake search + fetch. Every page states the facts of the subjects named in its URL, plus `page_extra`."""
    known = DEFAULT_FACTS if facts is None else facts

    def page_for(url: str) -> str:
        sentences = [f"Page at {url}.", *([page_extra] if page_extra else [])]
        for subject, attrs in known.items():
            if slugify(subject) in url:
                sentences += [f"{subject} {attribute} is {value}." for attribute, value in attrs.items()]
        return " ".join(sentences)

    async def search(args: dict[str, Any]) -> ToolResult:
        url = f"https://src.test/{slugify(args['query'])}"
        data = {"results": [{"url": url, "title": f"About {args['query']}", "snippet": "..."}]}
        return ToolResult(content=json.dumps(data), structured=data)

    async def fetch(args: dict[str, Any]) -> ToolResult:
        data = {
            "url": args["url"],
            "final_url": args["url"],
            "title": f"Page {args['url'][-20:]}",
            "text": page_for(args["url"]),
        }
        return ToolResult(content=json.dumps(data), structured=data)

    for name, tags, invoke, prop in (
        ("search", {"search", "web"}, search, "query"),
        ("fetch", {"fetch", "web"}, fetch, "url"),
    ):
        registry.register(
            ToolHandle(
                ToolDescriptor(
                    qualified_name=f"web__{name}",
                    server="web",
                    name=name,
                    description=name,
                    input_schema={
                        "type": "object",
                        "properties": {prop: {"type": "string"}},
                        "required": [prop],
                    },
                    permission=PermissionLevel.READ,
                    source="local",
                    capability_tags=frozenset(tags),
                ),
                invoke,
            )
        )


def web_search_only(registry: ToolRegistry) -> None:
    """Only the search tool: no page can be read, so evidence stays at snippets."""
    full = ToolRegistry()
    web_tools(full)
    registry.register(full.get("web__search"))  # type: ignore[arg-type]
