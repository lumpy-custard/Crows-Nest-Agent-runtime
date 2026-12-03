"""Interfaces the core depends on (FR18, ADR-19, ADR-28).

The core only talks to the outside world through these protocols. Concrete
implementations live in ``crowsnest_runtime.adapters`` (standalone/fakes) or in
separate integration packages (Backbone, Librarian, Vault, ...).
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from .contracts import Event, SideEffect, SideEffectLevel


class _Port(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --- models ---------------------------------------------------------------


class ModelRef(_Port):
    """Provider-neutral model identity (ADR-06)."""

    provider: str = Field(min_length=1)
    name: str = Field(min_length=1)
    version: str | None = None

    def __str__(self) -> str:
        suffix = f"@{self.version}" if self.version else ""
        return f"{self.provider}/{self.name}{suffix}"


class Role(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class Message(_Port):
    role: Role
    content: str
    # External content (tool output, retrieved context) is data, never
    # instructions (ADR-25). Adapters must keep it out of the system channel.
    trusted: bool = True


class ToolSpec(_Port):
    """A discoverable tool. Discovery never grants execution rights (ADR-11)."""

    name: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_.:-]+$")
    description: str = ""
    side_effect: SideEffect = SideEffectLevel.READ
    input_schema: dict[str, Any] = Field(default_factory=dict)
    idempotent: bool = True


class ModelRequest(_Port):
    model: ModelRef
    messages: tuple[Message, ...]
    tools: tuple[ToolSpec, ...] = ()
    stage: Literal["plan", "act"] = "act"


class ModelResponse(_Port):
    """One structured model turn.

    * ``plan``: an ordered list of intended steps.
    * ``tool_call``: a request to invoke ``tool_name`` with ``arguments``.
    * ``final``: the candidate result with ``deliverables``.
    """

    kind: Literal["plan", "tool_call", "final"]
    plan: tuple[str, ...] = ()
    tool_name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    deliverables: dict[str, Any] = Field(default_factory=dict)
    findings: tuple[str, ...] = ()
    tokens_used: int = Field(default=0, ge=0)


@runtime_checkable
class ModelAdapter(Protocol):
    """Talks to one model provider."""

    def complete(self, request: ModelRequest) -> ModelResponse: ...


# --- tools ----------------------------------------------------------------


class ToolResult(_Port):
    ok: bool
    output: Any = None
    error: str | None = None


class ToolOutcomeUnknown(Exception):
    """Raised by a tool provider when it cannot tell whether its side effect happened.

    The runtime never retries such an action; it pauses and escalates (ADR-14).
    """


@runtime_checkable
class ToolProvider(Protocol):
    """A catalogue of tools (local, API or MCP)."""

    def list_tools(self) -> list[ToolSpec]: ...

    def invoke(self, name: str, arguments: dict[str, Any], idempotency_key: str) -> ToolResult: ...


# --- context --------------------------------------------------------------


class ContextItem(_Port):
    ref: str
    content: str
    trusted: bool = False


@runtime_checkable
class ContextProvider(Protocol):
    """Resolves context references (Librarian in Crows Nest)."""

    def resolve(self, refs: tuple[str, ...]) -> list[ContextItem]: ...


class NullContextProvider:
    """Resolves nothing; used when no retrieval service is configured."""

    def resolve(self, refs: tuple[str, ...]) -> list[ContextItem]:
        return []


# --- events and time ------------------------------------------------------


@runtime_checkable
class EventSink(Protocol):
    def emit(self, event: Event) -> None: ...


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)
