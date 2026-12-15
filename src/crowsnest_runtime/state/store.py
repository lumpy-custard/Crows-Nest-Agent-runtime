"""Durable task store interface (FR10, FR11, FR16, ADR-14, ADR-38).

Everything durable goes through :class:`TaskStore`: the task queue, worker
leases, the action ledger, checkpoints and the event journal. SQLite is the
first implementation; a PostgreSQL implementation must pass the same
conformance suite (``tests/test_store_conformance.py``).

Ownership is fenced: each claim increments ``lease_token`` and every worker
write names the token it holds. A worker whose lease was taken over gets
:class:`LeaseLost` and must stop without writing anything else.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID

from ..core.contracts import Checkpoint, Event, Priority, Result, TaskContract, TaskStatus
from ..core.journal import Control, LeaseLost, StoredAction

CapacityClass = Literal["director", "standard"]

ACTIVE_STATUSES = (TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.PAUSED)
TERMINAL_STATUSES = (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED)


class StoreError(Exception):
    pass


class DuplicateTask(StoreError):
    pass


class TaskNotFound(StoreError):
    pass


class InvalidTransition(StoreError):
    pass


# Identities that are agents, not people. They may never approve anything (ADR-05, ADR-39).
AGENT_IDENTITY_PREFIXES = ("agent:", "instance:", "worker:")


def require_human(identity: str, what: str) -> None:
    if not identity.strip() or identity.strip().lower().startswith(AGENT_IDENTITY_PREFIXES):
        raise InvalidTransition(f"{what} must be recorded by a person, not '{identity}'")


__all__ = [
    "ACTIVE_STATUSES",
    "TERMINAL_STATUSES",
    "BudgetExtension",
    "CapacityClass",
    "Capacity",
    "DuplicateTask",
    "InvalidTransition",
    "Lease",
    "LeaseLost",
    "StoreError",
    "TaskNotFound",
    "TaskRecord",
    "TaskStore",
    "require_human",
]


@dataclass(frozen=True)
class BudgetExtension:
    """Extra budget granted by a director when resuming (ADR-09)."""

    steps: int = 0
    tool_calls: int = 0
    tokens: int = 0

    def __post_init__(self) -> None:
        if min(self.steps, self.tool_calls, self.tokens) < 0:
            raise ValueError("budget extensions cannot be negative")


@dataclass(frozen=True)
class Capacity:
    """Worker slots. ``reserved_for_directors`` slots are never used by standard work (ADR-10)."""

    max_concurrent: int = 2
    reserved_for_directors: int = 1

    def __post_init__(self) -> None:
        if self.max_concurrent < 1:
            raise ValueError("max_concurrent must be at least 1")
        if not 0 <= self.reserved_for_directors < self.max_concurrent:
            raise ValueError("reserved_for_directors must leave at least one standard slot")


@dataclass(frozen=True)
class TaskRecord:
    task_id: UUID
    director_id: str
    status: TaskStatus
    status_reason: str | None
    priority: Priority
    capacity_class: CapacityClass
    attempts: int
    contract: TaskContract
    result: Result | None
    control: Control
    extension: BudgetExtension
    lease_owner: str | None
    lease_expires_at: datetime | None
    created_at: datetime
    updated_at: datetime
    version: int

    def effective_contract(self) -> TaskContract:
        """The contract with any director-granted budget extensions applied."""
        ext = self.extension
        if ext == BudgetExtension():
            return self.contract
        limits = self.contract.limits
        tokens = limits.max_model_tokens
        return self.contract.model_copy(
            update={
                "limits": limits.model_copy(
                    update={
                        "max_steps": limits.max_steps + ext.steps,
                        "max_tool_calls": limits.max_tool_calls + ext.tool_calls,
                        "max_model_tokens": None if tokens is None else tokens + ext.tokens,
                    }
                )
            }
        )


@dataclass(frozen=True)
class Lease:
    task_id: UUID
    worker_id: str
    token: int
    expires_at: datetime
    task: TaskRecord


@runtime_checkable
class TaskStore(Protocol):
    # --- lifecycle ---------------------------------------------------------
    def migrate(self) -> None: ...

    def stats(self) -> dict[str, Any]:
        """Operational counters (task states, queue age, escalations, publishing lag)."""
        ...

    def close(self) -> None: ...

    # --- queue -------------------------------------------------------------
    def enqueue(self, contract: TaskContract, capacity_class: CapacityClass) -> TaskRecord: ...

    def get(self, task_id: UUID) -> TaskRecord: ...

    def list_tasks(self, status: TaskStatus | None = None) -> list[TaskRecord]: ...

    def claim(self, worker_id: str, lease_seconds: float, capacity: Capacity) -> Lease | None:
        """Atomically take the highest-priority runnable task, oldest first."""
        ...

    def renew(self, lease: Lease, lease_seconds: float) -> Lease: ...

    def requeue_expired(self, max_attempts: int) -> list[UUID]:
        """Return tasks with lapsed leases to the queue (or pause them past ``max_attempts``)."""
        ...

    def finish(self, lease: Lease, result: Result) -> TaskRecord: ...

    def defer(
        self, lease: Lease, reason: str, *, refund: bool = True, max_attempts: int | None = None
    ) -> TaskRecord:
        """Re-queue a running task whose attempt stopped because the execution
        infrastructure was unavailable (ADR-48). Checkpoints and the action ledger
        are kept. Fenced by the lease. With ``refund`` the attempt is not counted;
        without it, a task at ``max_attempts`` pauses as ``<reason>_repeatedly``."""
        ...

    # --- director controls -------------------------------------------------
    def set_priority(self, task_id: UUID, priority: Priority) -> TaskRecord: ...

    def request_control(self, task_id: UUID, control: Control) -> TaskRecord: ...

    def control(self, task_id: UUID) -> Control: ...

    def resume(self, task_id: UUID, extension: BudgetExtension) -> TaskRecord: ...

    def resolve_action(
        self,
        task_id: UUID,
        sequence: int,
        outcome: Literal["succeeded", "failed"],
        *,
        resolved_by: str,
        note: str,
    ) -> StoredAction: ...

    def decide_approval(
        self,
        task_id: UUID,
        sequence: int,
        approved: bool,
        *,
        decided_by: str,
        note: str,
    ) -> StoredAction:
        """Record a person's decision on an action awaiting approval (ADR-39)."""
        ...

    def pending_approvals(self) -> list[tuple[UUID, StoredAction]]: ...

    def answer_input(
        self, task_id: UUID, sequence: int, answer: str, *, answered_by: str
    ) -> StoredAction:
        """Record a person's answer to a question an agent asked (FR15)."""
        ...

    def pending_inputs(self) -> list[tuple[UUID, StoredAction]]: ...

    # --- journal (fenced by lease) -----------------------------------------
    def record_action(self, lease: Lease, action: StoredAction) -> None: ...

    def actions(self, task_id: UUID) -> list[StoredAction]: ...

    def save_checkpoint(self, lease: Lease, checkpoint: Checkpoint) -> None: ...

    def latest_checkpoint(self, task_id: UUID) -> Checkpoint | None: ...

    # --- events ------------------------------------------------------------
    def append_event(self, event: Event) -> None: ...

    def events(self, task_id: UUID) -> list[Event]: ...

    def events_after(self, position: int, limit: int = 100) -> list[tuple[int, Event]]:
        """Journal events after ``position`` in order, for publishers (ADR-41)."""
        ...
