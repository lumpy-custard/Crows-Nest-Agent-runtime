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

from .contracts import Event, InputEvidence, SideEffect, SideEffectLevel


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


class FileRejected(Exception):
    """A file deliverable failed a runtime check (missing, unsafe, too large...).

    This is a deficiency of the candidate result, so the agent may correct it.
    """


class InputUnavailable(Exception):
    """An authoritative validation input could not be captured, or its snapshot no
    longer matches what was captured (ADR-46). The task cannot be validated: it
    fails closed, before (or instead of) any acceptance.
    """


class InputRequest(_Port):
    """One authoritative validation input to snapshot before the agent runs (ADR-46)."""

    workspace: str
    path: str
    max_bytes: int = Field(default=50_000_000, ge=1)

    @property
    def ref(self) -> str:
        return f"{self.workspace}/{self.path}"


class EnvironmentUnavailable(Exception):
    """The execution infrastructure (e.g. the worker daemon) is unavailable, and the
    operation that raised this certainly did not start (DEP-PR-06, ADR-48).

    Not the task's fault: the attempt is deferred and the task re-queued with its
    checkpoints and action ledger intact, as after a crash, without counting the
    attempt. Never raised when an effect may already have happened: that is
    :class:`ToolOutcomeUnknown`.
    """


class CheckUnavailable(Exception):
    """A registered check could not run or produced no usable verdict.

    Not the agent's fault and not correctable: validation fails closed.
    """


class CapturedFile(_Port):
    """A runtime-owned copy of a file the agent wrote, taken for validation (ADR-43)."""

    path: str  # as the agent named it, normalised: /out/...
    retained: str  # the copy, relative to the execution workspace root
    check_path: str  # where checks see the copy: /evidence/<name>/<file>
    sha256: str
    size: int
    content: bytes


class CheckRun(_Port):
    """One run of a registered check in a fresh isolated worker (ADR-43)."""

    check_id: str
    version: int
    image: str | None = None
    code_dir: str  # host directory, mounted read-only at /check
    command: tuple[str, ...]
    stdin: str
    cycle: int
    timeout_s: float = 60
    max_output: int = 200_000
    # Mount the task's input snapshots at /inputs instead of the live /shared
    # workspaces (ADR-46): set for checks that declare authoritative inputs.
    snapshot_inputs: bool = False


class CheckRunResult(_Port):
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


@runtime_checkable
class ValidationEnvironment(Protocol):
    """Optional environment capabilities used by result validation (ADR-43).

    Files are read by the runtime, never taken on the model's word. Checks see
    only the captured copies (read-only at ``/evidence``), their own code
    (``/check``), and either the task's input snapshots (read-only at ``/inputs``,
    ADR-46) or, for checks without authoritative inputs, the task's shared
    workspaces (read-only at ``/shared``).
    """

    def capture(self, name: str, path: str, *, max_bytes: int, cycle: int) -> CapturedFile:
        """Copy an output file aside for validation; raises :class:`FileRejected`."""
        ...

    def run_check(self, run: CheckRun) -> CheckRunResult:
        """Run a check; raises :class:`CheckUnavailable` if it cannot run."""
        ...

    # Optional (ADR-46), detected rather than required so existing environments keep
    # working; a task with authoritative inputs fails closed without it:
    #
    #   input_evidence: InputEvidence | None
    #       The evidence the environment captured or re-verified while provisioning,
    #       for the ``inputs`` of its EnvironmentRequest. Provisioning raises
    #       InputUnavailable when it cannot.


@runtime_checkable
class EnvironmentProvider(Protocol):
    """Provisions an isolated environment for one task attempt (ADR-16, ADR-17)."""

    def provision(self, request: EnvironmentRequest) -> TaskEnvironment: ...


class EnvironmentRequest(_Port):
    task_id: str
    attempt_id: str
    shared_workspaces: tuple[tuple[str, Literal["read", "write"]], ...] = ()
    # Authoritative validation inputs (ADR-46): captured before the agent's worker
    # starts, or, when ``input_binding`` names the evidence an earlier attempt
    # captured, re-verified against it and never captured again.
    inputs: tuple[InputRequest, ...] = ()
    input_binding: InputEvidence | None = None


class InputLimits(_Port):
    """Operator limits on a task's input evidence (ADR-46)."""

    max_file_bytes: int = Field(default=100 * 1024 * 1024, ge=1)
    max_total_bytes: int = Field(default=1024 * 1024 * 1024, ge=1)
    max_files: int = Field(default=1000, ge=1)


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
