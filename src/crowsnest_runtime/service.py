"""Execution service: queue, leases, recovery and director controls (FR10, FR11, ADR-10, ADR-38).

The service owns task state; the core loop only sees a :class:`Journal`. A
worker claims the highest-priority runnable task under a lease, runs one
attempt of the loop with a journal bound to that lease, and stores the result.
A heartbeat thread renews the lease while the attempt runs. If the worker dies,
its lease lapses, ``requeue_expired`` returns the task to the queue, and the
next worker resumes from the last checkpoint, reconciling recorded actions
instead of repeating them.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from .core.contracts import Checkpoint, Event, Priority, TaskContract
from .core.journal import AttemptDeferred, Control, LeaseLost, ResumeState, StoredAction
from .core.loop import AgentRuntime
from .state.store import BudgetExtension, Capacity, CapacityClass, Lease, TaskRecord, TaskStore

log = logging.getLogger(__name__)


class StoreJournal:
    """A :class:`Journal` bound to one lease. Every write is fenced by the store."""

    def __init__(self, store: TaskStore, lease: Lease) -> None:
        self._store = store
        self._lease = lease

    def load(self) -> ResumeState:
        task_id = self._lease.task_id
        return ResumeState(
            checkpoint=self._store.latest_checkpoint(task_id),
            actions=tuple(self._store.actions(task_id)),
        )

    def record_action(self, action: StoredAction) -> None:
        self._store.record_action(self._lease, action)

    def save_checkpoint(self, checkpoint: Checkpoint) -> None:
        self._store.save_checkpoint(self._lease, checkpoint)

    def control(self) -> Control:
        return self._store.control(self._lease.task_id)


class StoreEventSink:
    """Appends every event to the store's durable event journal."""

    def __init__(self, store: TaskStore) -> None:
        self._store = store

    def emit(self, event: Event) -> None:
        self._store.append_event(event)


@dataclass(frozen=True)
class ServiceSettings:
    lease_seconds: float = 300.0
    max_attempts: int = 3
    capacity: Capacity = Capacity()

    def __post_init__(self) -> None:
        if self.lease_seconds < 3:
            raise ValueError("lease_seconds must be at least 3")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")


class _Heartbeat:
    def __init__(self, store: TaskStore, lease: Lease, seconds: float) -> None:
        self._store, self._lease, self._seconds = store, lease, seconds
        self._stop = threading.Event()
        self.lost = False
        self._thread = threading.Thread(target=self._run, daemon=True, name="lease-heartbeat")

    def __enter__(self) -> _Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join()

    def _run(self) -> None:
        while not self._stop.wait(self._seconds / 3):
            try:
                self._lease = self._store.renew(self._lease, self._seconds)
            except LeaseLost:
                self.lost = True
                return


class ExecutionService:
    def __init__(
        self,
        store: TaskStore,
        runtime: AgentRuntime,
        *,
        settings: ServiceSettings | None = None,
        worker_id: str | None = None,
        execution_available: Callable[[], bool] | None = None,
    ) -> None:
        self.store = store
        self.runtime = runtime
        self.settings = settings or ServiceSettings()
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        # ADR-48: no task is claimed while the execution infrastructure is unavailable.
        self.execution_available = execution_available
        # Called when an attempt defers: a fresh probe. Only a confirmed outage
        # refunds the attempt, so a task whose own workers keep dying (with the
        # daemon healthy) is bounded by max_attempts instead of looping.
        self.execution_probe: Callable[[], bool] | None = None
        self.deferred = 0

    # ---------------------------------------------------------- submission

    def submit(
        self, contract: TaskContract, capacity_class: CapacityClass = "standard"
    ) -> TaskRecord:
        return self.store.enqueue(contract, capacity_class)

    # ----------------------------------------------------------- execution

    def run_next(self) -> TaskRecord | None:
        """Recover lapsed leases, then claim and run one task. ``None`` if nothing ran."""
        self.store.requeue_expired(self.settings.max_attempts)
        if self.execution_available is not None and not self.execution_available():
            return None  # queued tasks wait; nothing is claimed or failed
        lease = self.store.claim(
            self.worker_id, self.settings.lease_seconds, self.settings.capacity
        )
        if lease is None:
            return None
        contract = lease.task.effective_contract()
        journal = StoreJournal(self.store, lease)
        try:
            with _Heartbeat(self.store, lease, self.settings.lease_seconds):
                result = self.runtime.run(contract, journal)
            return self.store.finish(lease, result)
        except LeaseLost:
            # Another worker owns the task now; this attempt's result is discarded.
            return None
        except AttemptDeferred as deferred:
            # The infrastructure went away before anything uncertain happened: the
            # task waits in the queue, uncounted, and resumes from its checkpoint.
            self.deferred += 1
            probe = self.execution_probe
            try:
                outage = probe is not None and not probe()
            except Exception:  # noqa: BLE001 - a failing probe is an outage
                outage = True
            log.warning(
                "task %s deferred (%s): %s",
                contract.task_id,
                "outage confirmed, attempt not counted" if outage else "attempt counted",
                deferred.detail[:200],
            )
            try:
                self.store.defer(
                    lease,
                    deferred.reason,
                    refund=outage,
                    max_attempts=self.settings.max_attempts,
                )
            except LeaseLost:
                pass
            return None

    def drain(self, max_tasks: int | None = None) -> list[TaskRecord]:
        """Run tasks until the queue has nothing claimable (or ``max_tasks`` ran)."""
        done: list[TaskRecord] = []
        while max_tasks is None or len(done) < max_tasks:
            record = self.run_next()
            if record is None:
                break
            done.append(record)
        return done

    # ----------------------------------------------------- director controls

    def pause(self, task_id: UUID) -> TaskRecord:
        return self.store.request_control(task_id, Control.PAUSE)

    def cancel(self, task_id: UUID, *, immediate: bool = False) -> TaskRecord:
        control = Control.CANCEL_IMMEDIATE if immediate else Control.CANCEL
        return self.store.request_control(task_id, control)

    def resume(self, task_id: UUID, extension: BudgetExtension | None = None) -> TaskRecord:
        return self.store.resume(task_id, extension or BudgetExtension())

    def reprioritise(self, task_id: UUID, priority: Priority) -> TaskRecord:
        return self.store.set_priority(task_id, priority)

    def approve(self, task_id: UUID, sequence: int, *, by: str, note: str) -> StoredAction:
        return self.store.decide_approval(task_id, sequence, True, decided_by=by, note=note)

    def deny(self, task_id: UUID, sequence: int, *, by: str, note: str) -> StoredAction:
        return self.store.decide_approval(task_id, sequence, False, decided_by=by, note=note)

    def answer(self, task_id: UUID, sequence: int, answer: str, *, by: str) -> StoredAction:
        return self.store.answer_input(task_id, sequence, answer, answered_by=by)

    def resolve(
        self,
        task_id: UUID,
        sequence: int,
        outcome: Literal["succeeded", "failed"],
        *,
        resolved_by: str,
        note: str,
    ) -> StoredAction:
        return self.store.resolve_action(
            task_id, sequence, outcome, resolved_by=resolved_by, note=note
        )
