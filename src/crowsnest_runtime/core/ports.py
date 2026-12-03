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
    skills: tuple[SkillSpec, ...] = ()
    stage: Literal["plan", "act"] = "act"


class TokenUsage(_Port):
    """Token consumption for one model call.

    ``source`` is ``provider`` when the upstream reported it and ``estimated``
    when it did not, so budgets stay enforceable and the gap stays visible.
    """

    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    source: Literal["provider", "estimated"] = "provider"


class ModelResponse(_Port):
    """One structured model turn.

    * ``plan``: an ordered list of intended steps.
    * ``tool_call``: a request to invoke ``tool_name`` with ``arguments``.
    * ``load_skill``: load the instructions of skill ``skill_name``.
    * ``final``: the candidate result with ``deliverables``.
    """

    kind: Literal["plan", "tool_call", "load_skill", "final"]
    skill_name: str | None = None
    plan: tuple[str, ...] = ()
    tool_name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    deliverables: dict[str, Any] = Field(default_factory=dict)
    findings: tuple[str, ...] = ()
    tokens_used: int = Field(default=0, ge=0)
    usage: TokenUsage | None = None
    # Model identity reported by the provider, when it reports one.
    provider_model: str | None = None


@runtime_checkable
class ModelAdapter(Protocol):
    """Talks to one model provider."""

    def complete(self, request: ModelRequest) -> ModelResponse: ...


# --- tools ----------------------------------------------------------------


class ToolResult(_Port):
    ok: bool
    output: Any = None
    error: str | None = None
    # Set by services that enforce version checks or locks on writes (FR16).
    conflict: bool = False
    # Set by tools that hand a question to a person (FR15): the task pauses until
    # a person answers, and the answer becomes this call's output.
    awaiting_input: bool = False


class ToolOutcomeUnknown(Exception):
    """Raised by a tool provider when it cannot tell whether its side effect happened.

    The runtime never retries such an action; it pauses and escalates (ADR-14).
    """


@runtime_checkable
class ToolProvider(Protocol):
    """A catalogue of tools (local, API or MCP)."""

    def list_tools(self) -> list[ToolSpec]: ...

    def invoke(self, name: str, arguments: dict[str, Any], idempotency_key: str) -> ToolResult: ...


# --- skills ---------------------------------------------------------------


class SkillSpec(_Port):
    """A discoverable skill: how to do some kind of work (ADR-12)."""

    name: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_.:-]+$")
    version: str = "1"
    description: str = ""


class Skill(_Port):
    spec: SkillSpec
    instructions: str


@runtime_checkable
class SkillProvider(Protocol):
    """A versioned skill catalogue maintained by authorised maintainers."""

    def list_skills(self) -> list[SkillSpec]: ...

    def load(self, name: str) -> Skill: ...


# --- credentials ----------------------------------------------------------


class Secret:
    """A credential value that never prints itself (ADR-31).

    Only tool adapters see the value; it is never placed in model context,
    events or worker environments.
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not value:
            raise ValueError("empty secret")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret('[REDACTED]')"

    __str__ = __repr__


class CredentialDenied(Exception):
    pass


@runtime_checkable
class CredentialBroker(Protocol):
    """Hands short-lived credentials to adapters (Vault in Crows Nest)."""

    def lease(self, credential_id: str, *, task_id: str, purpose: str) -> Secret: ...


# --- task environment -----------------------------------------------------


@runtime_checkable
class TaskEnvironment(Protocol):
    """Per-task resources (worker, workspaces) and the tools bound to them."""

    @property
    def tools(self) -> list[ToolProvider]: ...

    def describe(self) -> dict[str, Any]: ...

    def close(self) -> None: ...


@runtime_checkable
class EnvironmentProvider(Protocol):
    """Provisions an isolated environment for one task attempt (ADR-16, ADR-17)."""

    def provision(self, request: EnvironmentRequest) -> TaskEnvironment: ...


class EnvironmentRequest(_Port):
    task_id: str
    attempt_id: str
    shared_workspaces: tuple[tuple[str, Literal["read", "write"]], ...] = ()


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


ModelRequest.model_rebuild()
EnvironmentRequest.model_rebuild()
