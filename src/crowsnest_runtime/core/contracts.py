"""Versioned task, result, event and checkpoint contracts (FR05, ADR-24).

These are the machine-readable coordination contracts of the runtime. They are
deliberately free of infrastructure concerns: no Backbone, storage or model
vendor types appear here, so the core can run standalone (ADR-19).

All contracts reject unknown fields and are immutable once constructed, so an
invalid or tampered contract fails at the boundary instead of deep inside the
execution loop.
"""

from __future__ import annotations

from datetime import datetime
from enum import IntEnum, StrEnum
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from .schema import check_schema

TASK_SCHEMA_VERSION = 1
RESULT_SCHEMA_VERSION = 1
EVENT_SCHEMA_VERSION = 1
CHECKPOINT_SCHEMA_VERSION = 1


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Priority(IntEnum):
    """Higher value runs first. Directors may reprioritise (ADR-10)."""

    LOW = 10
    NORMAL = 50
    HIGH = 80
    URGENT = 100


class SideEffectLevel(IntEnum):
    """Ordered side-effect classes (ADR-18). A grant at one level covers lower ones."""

    READ = 1
    PREPARE = 2
    MODIFY = 3
    EXECUTE = 4


def _by_name(enum: type[IntEnum]):
    """Accept enum members, their integer values, or case-insensitive names (for YAML)."""

    def parse(value: Any) -> Any:
        if isinstance(value, str) and not isinstance(value, enum):
            try:
                return enum[value.strip().upper()]
            except KeyError:
                names = ", ".join(m.name.lower() for m in enum)
                raise ValueError(f"expected one of: {names}") from None
        return value

    return parse


SideEffect = Annotated[SideEffectLevel, BeforeValidator(_by_name(SideEffectLevel))]
PriorityLevel = Annotated[Priority, BeforeValidator(_by_name(Priority))]


class WorkspaceGrant(_Contract):
    """Access to a shared task workspace (ADR-16). Private workspaces need no grant."""

    workspace_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")
    mode: Literal["read", "write"] = "read"


class CapabilityScope(_Contract):
    """What a task may do. Anything not granted here is denied (fail closed).

    ``allowed_tools`` restricts which tools may be *executed*; discovery of other
    tools may still happen but never implies authority (ADR-11).
    """

    allowed_tools: frozenset[str] = frozenset()
    max_side_effect: SideEffect = SideEffectLevel.READ
    shared_workspaces: tuple[WorkspaceGrant, ...] = ()

    @field_validator("shared_workspaces")
    @classmethod
    def _unique_workspaces(cls, v: tuple[WorkspaceGrant, ...]) -> tuple[WorkspaceGrant, ...]:
        ids = [g.workspace_id for g in v]
        if len(ids) != len(set(ids)):
            raise ValueError("each shared workspace may be granted only once")
        return v


class Limits(_Contract):
    """Per-task budget (ADR-09). Exhausting any limit pauses and escalates."""

    max_steps: int = Field(default=20, ge=1, le=10_000)
    max_tool_calls: int = Field(default=20, ge=0, le=10_000)
    max_model_tokens: int | None = Field(default=None, ge=1)


class RiskPolicy(_Contract):
    """Task risk (ADR-08). The class must be one the operator configured; its rules
    (approval threshold, mandatory independent review) are applied by the runtime.
    ``requires_human_approval`` additionally requires approval for anything above READ.
    """

    risk_class: str = Field(default="low", pattern=r"^[a-z][a-z0-9_-]*$")
    requires_human_approval: bool = False


CHECK_ID = r"^[a-z][a-z0-9_-]*(\.[a-z][a-z0-9_-]*)*$"


class CheckRef(_Contract):
    """A deterministic validator ("check") the result must pass (ADR-43).

    Checks are registered, versioned and pinned by the operator; a task only names
    them and supplies parameters. Unknown checks reject the task.
    """

    id: str = Field(pattern=CHECK_ID, max_length=120)
    params: dict[str, Any] = Field(default_factory=dict)


class ValidationPolicy(_Contract):
    """How the result is checked before it is accepted (ADR-08, ADR-43).

    Structural and artifact checks always run; ``deterministic_checks`` is kept for
    contract compatibility and cannot switch them off. ``checks`` adds registered
    deterministic validators; operator policy can require more, never fewer.
    """

    deterministic_checks: bool = True
    independent_review: bool = False
    max_correction_cycles: int = Field(default=2, ge=0, le=10)
    checks: tuple[CheckRef, ...] = ()

    @field_validator("checks")
    @classmethod
    def _distinct_checks(cls, v: tuple[CheckRef, ...]) -> tuple[CheckRef, ...]:
        if len({c.id for c in v}) != len(v):
            raise ValueError("each check may be named only once")
        return v


# Media types the runtime can verify itself for artifact deliverables.
ARTIFACT_MEDIA_TYPES = ("application/json", "text/csv", "text/markdown", "text/plain")


class Deliverable(_Contract):
    """A named output the task must produce.

    ``kind`` says how the runtime obtains and verifies it (ADR-43):

    - ``value``: the model returns the value itself.
    - ``artifact``: the model returns the path of a file it wrote under ``/out``.
      The runtime opens the file itself (regular file, no links, inside ``/out``),
      checks its format, keeps an integrity-hashed copy and records it in the
      result's artifact manifest. A path to a missing file fails validation.
    - ``structured``: like ``artifact`` but a JSON file whose *content* becomes the
      deliverable. The runtime reads it; the model never retypes the figures.
    """

    name: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9_.-]+$")
    description: str = Field(default="", max_length=2_000)
    required: bool = True
    kind: Literal["value", "artifact", "structured"] = "value"
    # For artifacts; structured deliverables are always application/json.
    media_type: Literal["application/json", "text/csv", "text/markdown", "text/plain"] | None = None
    max_bytes: int = Field(default=1_000_000, ge=1, le=50_000_000)
    # JSON Schema subset checked deterministically: against the value, or against
    # the parsed content of a structured or JSON artifact deliverable.
    output_schema: dict[str, Any] | None = None

    @field_validator("output_schema")
    @classmethod
    def _supported_schema(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        if v is not None:
            check_schema(v)  # SchemaError is a ValueError: the contract is rejected
        return v

    @model_validator(mode="after")
    def _kind_rules(self) -> Deliverable:
        if self.kind == "value" and self.media_type is not None:
            raise ValueError(f"deliverable '{self.name}': media_type is only for files")
        if self.kind == "structured" and self.media_type not in (None, "application/json"):
            raise ValueError(f"deliverable '{self.name}': structured deliverables are JSON")
        if self.kind == "artifact" and self.media_type is None:
            raise ValueError(
                f"deliverable '{self.name}': artifacts need a media_type "
                f"({', '.join(ARTIFACT_MEDIA_TYPES)})"
            )
        if (
            self.kind == "artifact"
            and self.output_schema is not None
            and self.media_type != "application/json"
        ):
            raise ValueError(
                f"deliverable '{self.name}': output_schema needs JSON content "
                "(use kind structured or media_type application/json)"
            )
        return self

    @property
    def is_file(self) -> bool:
        return self.kind != "value"


class TaskContract(_Contract):
    """Structured assignment from a director to the execution service (FR05)."""

    schema_version: int = TASK_SCHEMA_VERSION
    task_id: UUID = Field(default_factory=uuid4)
    correlation_id: UUID = Field(default_factory=uuid4)
    parent_task_id: UUID | None = None
    director_id: str = Field(min_length=1)
    agent_definition: str = Field(min_length=1)
    agent_definition_version: int = Field(ge=1)
    objective: str = Field(min_length=1, max_length=20_000)
    context_refs: tuple[str, ...] = ()
    deliverables: tuple[Deliverable, ...] = Field(min_length=1)
    completion_criteria: tuple[str, ...] = Field(min_length=1)
    constraints: tuple[str, ...] = ()
    capability_scope: CapabilityScope = CapabilityScope()
    risk_policy: RiskPolicy = RiskPolicy()
    priority: PriorityLevel = Priority.NORMAL
    limits: Limits = Limits()
    validation_policy: ValidationPolicy = ValidationPolicy()
    effective_config_ref: str | None = None

    @field_validator("schema_version")
    @classmethod
    def _known_schema(cls, v: int) -> int:
        if v != TASK_SCHEMA_VERSION:
            raise ValueError(f"unsupported task schema_version {v}")
        return v

    @field_validator("completion_criteria")
    @classmethod
    def _non_blank_criteria(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if any(not c.strip() for c in v):
            raise ValueError("completion criteria must not be blank")
        return v

    @model_validator(mode="after")
    def _unique_deliverables(self) -> TaskContract:
        names = [d.name for d in self.deliverables]
        if len(names) != len(set(names)):
            raise ValueError("deliverable names must be unique")
        if self.parent_task_id is not None and self.parent_task_id == self.task_id:
            raise ValueError("a task cannot be its own parent")
        return self


class TaskStatus(StrEnum):
    """Lifecycle states from ARCHITECTURE.md. Phase 1 uses a subset."""

    QUEUED = "queued"
    RUNNING = "running"
    WAITING = "waiting"
    PAUSED = "paused"
    VALIDATING = "validating"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"


class ValidationStatus(StrEnum):
    NOT_RUN = "not_run"
    PASSED = "passed"
    FAILED = "failed"


class ResourceUsage(_Contract):
    steps: int = 0
    tool_calls: int = 0
    model_calls: int = 0
    model_tokens: int = 0


class FailureReport(_Contract):
    """Explains why work stopped and what may already have happened (ADR-09, ADR-32)."""

    reason: str
    detail: str = ""
    completed_effects: tuple[str, ...] = ()
    uncertain_effects: tuple[str, ...] = ()
    resumable: bool = False
    # Actions waiting for a human decision, as "tool#sequence" (ADR-39).
    pending_approvals: tuple[str, ...] = ()
    # Questions waiting for a person's answer, as "tool#sequence".
    pending_inputs: tuple[str, ...] = ()


class MemoryProposal(_Contract):
    """A proposal to durable memory; never a direct write (ADR-07)."""

    summary: str = Field(min_length=1, max_length=4_000)
    evidence_refs: tuple[str, ...] = ()


class ArtifactRecord(_Contract):
    """Integrity manifest entry for a file deliverable (ADR-43).

    ``path`` is where the agent wrote it (``/out/...``); ``retained`` is the
    runtime's own copy, relative to the execution workspace root, that was
    validated and is kept after the worker is destroyed.
    """

    name: str
    path: str
    retained: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    bytes: int = Field(ge=0)
    media_type: str


class InputRecord(_Contract):
    """An authoritative validation input, captured by the runtime before the agent
    ran (ADR-46). ``retained`` is the snapshot, relative to the execution workspace
    root; workers see it read-only at ``/inputs/<file>``.
    """

    ref: str  # "<workspace id>/<relative path>" as the task named it
    workspace: str  # the source workspace id
    path: str  # the file's path inside that workspace
    file: str  # the snapshot's path under /inputs
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    bytes: int = Field(ge=0)
    retained: str


class InputEvidence(_Contract):
    """The task's input evidence manifest (ADR-46): which source data the task was
    started on, captured once for the task and never replaced. ``manifest_sha256`` is
    the hash of the manifest file the runtime wrote, so the binding can be re-verified
    on every attempt and before every validation."""

    snapshot_id: UUID
    task_id: UUID
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    captured_at: datetime
    files: tuple[InputRecord, ...]

    def identity(self) -> dict[str, Any]:
        """What events and checks carry: ids and hashes, never host paths or content."""
        return {
            "snapshot_id": str(self.snapshot_id),
            "manifest_sha256": self.manifest_sha256,
            "captured_at": self.captured_at.isoformat(),
            "files": [
                f.model_dump(include={"ref", "workspace", "path", "sha256", "bytes"})
                for f in self.files
            ],
        }


class CoveredDeliverable(_Contract):
    """A deliverable a check says it examined, and the hash of the copy it read (ADR-45)."""

    deliverable: str
    sha256: str | None = None


class CheckOutcome(_Contract):
    """What one registered check concluded about one candidate (ADR-43).

    ``params`` are the effective parameters it ran with, after the operator's
    rules; ``covered`` what it confirmed it examined (ADR-45). Both are for audit.
    """

    id: str
    version: int
    digest: str
    passed: bool
    findings: tuple[str, ...] = ()
    params: dict[str, Any] = Field(default_factory=dict)
    covered: tuple[CoveredDeliverable, ...] = ()


class ValidationRecord(_Contract):
    """Evidence of one validation pass of a candidate result (ADR-43)."""

    cycle: int = Field(ge=0)
    passed: bool
    stages: tuple[str, ...] = ()
    deficiencies: tuple[str, ...] = ()
    artifacts: tuple[ArtifactRecord, ...] = ()
    # The input snapshots the checks judged against, and their manifest (ADR-46).
    inputs: tuple[InputRecord, ...] = ()
    input_snapshot_id: UUID | None = None
    input_manifest_sha256: str | None = None
    checks: tuple[CheckOutcome, ...] = ()
    reviewer: str | None = None


class Result(_Contract):
    """Structured outcome returned to the director (ADR-24)."""

    schema_version: int = RESULT_SCHEMA_VERSION
    task_id: UUID
    attempt_id: UUID
    status: TaskStatus
    deliverables: dict[str, Any] = Field(default_factory=dict)
    findings: tuple[str, ...] = ()
    outstanding_issues: tuple[str, ...] = ()
    action_ledger: tuple[ActionRecord, ...] = ()
    resource_usage: ResourceUsage = ResourceUsage()
    validation_status: ValidationStatus = ValidationStatus.NOT_RUN
    memory_proposals: tuple[MemoryProposal, ...] = ()
    failure_report: FailureReport | None = None
    # Integrity manifest of file deliverables, as validated (ADR-43).
    artifacts: tuple[ArtifactRecord, ...] = ()
    # Every validation pass of this attempt, including corrected candidates.
    validation_evidence: tuple[ValidationRecord, ...] = ()
    # The source data the task was started on and validated against (ADR-46).
    input_evidence: InputEvidence | None = None

    @model_validator(mode="after")
    def _failure_needs_report(self) -> Result:
        needs_report = (TaskStatus.FAILED, TaskStatus.PAUSED, TaskStatus.CANCELLED)
        if self.status in needs_report and self.failure_report is None:
            raise ValueError(f"{self.status.value} result requires a failure_report")
        if self.status is TaskStatus.COMPLETED and self.validation_status is not (
            ValidationStatus.PASSED
        ):
            raise ValueError("a completed result must have passed validation")
        return self


class ActionOutcome(StrEnum):
    INTENDED = "intended"
    DENIED = "denied"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"
    # Risk-gated actions (ADR-39): recorded with exact arguments, decided by a person.
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    # A question to a person (FR15): becomes SUCCEEDED, with the answer, once answered.
    AWAITING_INPUT = "awaiting_input"


class ActionRecord(_Contract):
    """One entry in the action ledger: intent is recorded before invocation."""

    action_id: UUID
    sequence: int = Field(ge=0)
    tool: str
    side_effect: SideEffectLevel
    idempotency_key: str
    outcome: ActionOutcome
    detail: str = ""


class Event(_Contract):
    """Structured, redacted runtime event (ADR-20).

    Field naming mirrors the Crows Nest event envelope where it overlaps so a
    Backbone adapter can map it, but the core does not depend on that schema.
    """

    schema_version: int = EVENT_SCHEMA_VERSION
    event_id: UUID = Field(default_factory=uuid4)
    task_id: UUID
    correlation_id: UUID
    causation_id: UUID | None = None
    actor_id: str
    timestamp: datetime
    sequence: int = Field(ge=0)
    event_type: str = Field(pattern=r"^[a-z0-9]+([._-][a-z0-9]+)*$")
    payload: dict[str, Any] = Field(default_factory=dict)


class Checkpoint(_Contract):
    """Durable execution state at a safe step boundary (FR10, ADR-14).

    Written only between steps, never mid-action. Actions recorded after the
    checkpoint's ``action_ledger_position`` are reconciled on resume rather
    than replayed blindly.
    """

    schema_version: int = CHECKPOINT_SCHEMA_VERSION
    task_id: UUID
    sequence: int = Field(ge=0)
    state: TaskStatus
    plan: tuple[str, ...] = ()
    context_refs: tuple[str, ...] = ()
    summary: str = ""
    # Conversation so far, as serialised messages. Compaction arrives with FR12.
    transcript: tuple[dict[str, Any], ...] = ()
    loaded_skills: tuple[str, ...] = ()
    action_ledger_position: int = Field(default=0, ge=0)
    usage: ResourceUsage = ResourceUsage()
    corrections: int = Field(default=0, ge=0)
    findings: tuple[str, ...] = ()
    validation_evidence: tuple[ValidationRecord, ...] = ()
    validation_status: ValidationStatus = ValidationStatus.NOT_RUN
    configuration_version: str
    # The task's input evidence, bound durably the moment it is captured (ADR-46).
    input_evidence: InputEvidence | None = None
    # False only for the checkpoint written right after the inputs were captured,
    # before the agent's first step: a resume from it starts the task afresh.
    started: bool = True


Result.model_rebuild()
