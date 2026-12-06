"""Central tool registry.

Holds every known tool regardless of source. Phase 2 adds MCP servers that register/unregister their
tools on discovery and refresh; Phase 3 adds task-aware ranking in `select`.
"""

from __future__ import annotations

from collections.abc import Iterable

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from app.core.logging import get_logger
from app.llm.types import ToolSpec
from app.tools.base import ToolHandle

log = get_logger(__name__)


class ToolRegistrationError(ValueError):
    pass


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolHandle] = {}
        self.version = 0

    @staticmethod
    def _validate(handle: ToolHandle) -> None:
        d = handle.descriptor
        if d.input_schema.get("type") != "object":
            raise ToolRegistrationError(f"Tool '{d.qualified_name}': input schema must be an object")
        try:
            Draft202012Validator.check_schema(d.input_schema)
        except SchemaError as exc:
            raise ToolRegistrationError(
                f"Tool '{d.qualified_name}': invalid input schema: {exc.message}"
            ) from exc

    def register(self, handle: ToolHandle) -> None:
        self._validate(handle)
        d = handle.descriptor
        if d.qualified_name in self._tools:
            log.info("tools.replaced", tool=d.qualified_name)
        self._tools[d.qualified_name] = handle
        self.version += 1

    def replace_server(self, server: str, handles: list[ToolHandle]) -> int:
        """Atomically swap all tools of one server (used on discovery and refresh). Tools with
        invalid schemas or colliding names are skipped and logged; the rest are registered."""
        accepted: dict[str, ToolHandle] = {}
        for handle in handles:
            d = handle.descriptor
            try:
                self._validate(handle)
            except ToolRegistrationError as exc:
                log.warning("tools.rejected", server=server, tool=d.name, reason=str(exc))
                continue
            owner = self._tools.get(d.qualified_name)
            if d.qualified_name in accepted or (owner is not None and owner.descriptor.server != server):
                log.warning("tools.name_collision", server=server, tool=d.name, qualified=d.qualified_name)
                continue
            accepted[d.qualified_name] = handle
        remaining = {k: h for k, h in self._tools.items() if h.descriptor.server != server}
        self._tools = {**remaining, **accepted}
        self.version += 1
        return len(accepted)

    def set_server_available(self, server: str, available: bool) -> None:
        changed = False
        for key, handle in self._tools.items():
            if handle.descriptor.server == server and handle.descriptor.available != available:
                descriptor = handle.descriptor.model_copy(update={"available": available})
                self._tools[key] = ToolHandle(descriptor=descriptor, invoke=handle.invoke)
                changed = True
        if changed:
            self.version += 1

    def unregister_server(self, server: str) -> None:
        removed = [k for k, h in self._tools.items() if h.descriptor.server == server]
        for key in removed:
            del self._tools[key]
        if removed:
            self.version += 1

    def get(self, qualified_name: str) -> ToolHandle | None:
        return self._tools.get(qualified_name)

    def all(self) -> list[ToolHandle]:
        return sorted(self._tools.values(), key=lambda h: h.descriptor.qualified_name)

    def usable(self) -> list[ToolHandle]:
        return [h for h in self.all() if h.descriptor.enabled and h.descriptor.available]

    def select(self, *, limit: int = 6, tags: Iterable[str] | None = None) -> list[ToolSpec]:
        """Tools offered to the model for one step. Small models degrade with long tool lists, so
        the list is capped. Phase 1: optional tag filter; Phase 3 adds relevance ranking."""
        wanted = set(tags or ())
        handles = [h for h in self.usable() if not wanted or wanted & set(h.descriptor.capability_tags)]
        return [h.descriptor.to_spec() for h in handles[:limit]]
