"""The loop's durability interface (FR10, FR11, FR17, ADR-14, ADR-32).

The core never talks to a database. It records actions and checkpoints and
asks for control signals through a :class:`Journal`; the execution service
binds a journal to a durable store and a worker lease.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from .contracts import ActionRecord, Checkpoint


class Control(StrEnum):
    """Director requests the loop honours at safe boundaries."""

    NONE = "none"
    PAUSE = "pause"
    CANCEL = "cancel"  # graceful: finish the current step, then stop
    CANCEL_IMMEDIATE = "cancel_immediate"  # stop before any further external action


@dataclass(frozen=True)
class StoredAction:
    """An action ledger entry with the data needed to reconcile it on resume.

    ``arguments`` and ``output`` stay inside the durable store; they are not
    copied into events or results.
    """

    record: ActionRecord
    arguments: dict[str, Any] = field(default_factory=dict)
    output: Any = None


@dataclass(frozen=True)
class ResumeState:
    checkpoint: Checkpoint | None
    actions: tuple[StoredAction, ...] = ()


class LeaseLost(Exception):
    """This worker no longer owns the task (fencing). Stop without writing anything."""


class AttemptDeferred(Exception):
    """The execution infrastructure became unavailable before anything uncertain
    happened (DEP-PR-06, ADR-48). The attempt stops without a result; the caller
    re-queues the task, uncounted, with its checkpoints and action ledger intact,
    exactly as if the process had stopped at this point."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


@runtime_checkable
class Journal(Protocol):
    def load(self) -> ResumeState: ...

    def record_action(self, action: StoredAction) -> None:
        """Durably upsert an action by sequence. Must complete before invocation."""
        ...

    def save_checkpoint(self, checkpoint: Checkpoint) -> None: ...

    def control(self) -> Control: ...


class InMemoryJournal:
    """Non-durable journal; the default when no store is configured."""

    def __init__(self) -> None:
        self.actions: dict[int, StoredAction] = {}
        self.checkpoints: list[Checkpoint] = []
        self.requested: Control = Control.NONE

    def load(self) -> ResumeState:
        return ResumeState(
            checkpoint=self.checkpoints[-1] if self.checkpoints else None,
            actions=tuple(self.actions[k] for k in sorted(self.actions)),
        )

    def record_action(self, action: StoredAction) -> None:
        self.actions[action.record.sequence] = action

    def save_checkpoint(self, checkpoint: Checkpoint) -> None:
        self.checkpoints.append(checkpoint)

    def control(self) -> Control:
        return self.requested
