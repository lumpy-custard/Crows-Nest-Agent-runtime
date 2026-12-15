"""SQLite implementation of :class:`TaskStore` (ADR-38).

Single-host and file-based. All SQL is kept portable (no SQLite-only types or
functions in queries) so a PostgreSQL store can mirror it and pass the same
conformance suite. Writes that claim or change ownership run in
``BEGIN IMMEDIATE`` transactions, so two workers cannot claim the same task.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from importlib import resources
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from ..core.contracts import (
    ActionOutcome,
    ActionRecord,
    Checkpoint,
    Event,
    Priority,
    Result,
    SideEffectLevel,
    TaskContract,
    TaskStatus,
)
from ..core.journal import Control, LeaseLost, StoredAction
from ..core.ports import Clock, SystemClock
from .store import (
    BudgetExtension,
    Capacity,
    CapacityClass,
    DuplicateTask,
    InvalidTransition,
    Lease,
    TaskNotFound,
    TaskRecord,
    require_human,
)

_MIGRATIONS = "crowsnest_runtime.state.migrations.sqlite"


class SchemaTooNew(RuntimeError):
    """The database was migrated by a newer release."""


def apply_migrations(db: sqlite3.Connection, now: str) -> None:
    """Apply pending numbered migrations inside the caller's transaction."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    done = {r[0] for r in db.execute("SELECT version FROM schema_migrations")}
    files = sorted(
        (f for f in resources.files(_MIGRATIONS).iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    known = {f.name.removesuffix(".sql") for f in files}
    unknown = sorted(done - known)
    if unknown:
        # A rollback to an older release must not run on a schema it does not
        # understand (ADR-42): restore the backup taken before the upgrade instead.
        raise SchemaTooNew(
            f"database has migrations {unknown} that this release does not know; "
            "it was upgraded by a newer release. Restore the pre-upgrade backup to "
            "roll back (docs/RELEASE.md)"
        )
    for f in files:
        version = f.name.removesuffix(".sql")
        if version in done:
            continue
        for statement in f.read_text(encoding="utf-8").split(";"):
            if statement.strip():
                db.execute(statement)
        db.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)", (version, now)
        )


def _ts(value: datetime) -> str:
    # Fixed-width UTC so lexical order equals time order.
    if value.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _parse_ts(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.strptime(value[:-1], "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=UTC)


class SQLiteTaskStore:
    def __init__(self, path: str | Path, *, clock: Clock | None = None) -> None:
        self._path = str(path)
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or SystemClock()
        self._lock = threading.RLock()
        self._db = sqlite3.connect(
            self._path, isolation_level=None, check_same_thread=False, timeout=30
        )
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        if self._path != ":memory:":
            self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA synchronous = FULL")

    # ------------------------------------------------------------ lifecycle

    def migrate(self) -> None:
        with self._tx() as db:
            apply_migrations(db, self._now())

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ---------------------------------------------------------------- queue

    def enqueue(self, contract: TaskContract, capacity_class: CapacityClass) -> TaskRecord:
        now = self._now()
        with self._tx() as db:
            if db.execute(
                "SELECT 1 FROM tasks WHERE task_id = ?", (str(contract.task_id),)
            ).fetchone():
                raise DuplicateTask(f"task {contract.task_id} already exists")
            seq = db.execute("SELECT COALESCE(MAX(queue_seq), 0) + 1 FROM tasks").fetchone()[0]
            db.execute(
                "INSERT INTO tasks (task_id, correlation_id, director_id, status, priority, "
                "capacity_class, queue_seq, contract_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(contract.task_id),
                    str(contract.correlation_id),
                    contract.director_id,
                    TaskStatus.QUEUED.value,
                    int(contract.priority),
                    capacity_class,
                    seq,
                    contract.model_dump_json(),
                    now,
                    now,
                ),
            )
        return self.get(contract.task_id)

    def get(self, task_id: UUID) -> TaskRecord:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (str(task_id),)
            ).fetchone()
        if row is None:
            raise TaskNotFound(f"no task {task_id}")
        return _record(row)

    def list_tasks(self, status: TaskStatus | None = None) -> list[TaskRecord]:
        sql = "SELECT * FROM tasks"
        args: tuple[Any, ...] = ()
        if status is not None:
            sql += " WHERE status = ?"
            args = (status.value,)
        sql += " ORDER BY created_at, queue_seq"
        with self._lock:
            return [_record(r) for r in self._db.execute(sql, args)]

    TERMINAL = (TaskStatus.COMPLETED.value, TaskStatus.FAILED.value, TaskStatus.CANCELLED.value)

    def prune(
        self,
        *,
        checkpoints_before: datetime | None = None,
        events_before: datetime | None = None,
        tasks_before: datetime | None = None,
        inbox_before: datetime | None = None,
        publishing: bool = False,
        apply: bool = False,
    ) -> dict[str, int]:
        """Delete retained data of *finished* tasks last updated before each cutoff.

        Queued, running and paused tasks are never touched, and events Backbone
        has not yet been offered are kept. Dry run unless ``apply``.
        """
        counts = {"checkpoints": 0, "events": 0, "tasks": 0, "actions": 0, "inbox": 0}
        terminal = ",".join("?" * len(self.TERMINAL))
        with self._tx() as db:
            cursor = db.execute(
                "SELECT position FROM publish_cursors WHERE name = 'backbone'"
            ).fetchone()
            # With Backbone publishing on, only events already offered may go.
            published_upto = cursor[0] if cursor is not None else (0 if publishing else None)

            def finished(before: datetime) -> str:
                return (
                    f"SELECT task_id FROM tasks WHERE status IN ({terminal}) "
                    f"AND updated_at < '{_ts(before)}'"
                )

            plan: list[tuple[str, str, tuple[Any, ...]]] = []
            if checkpoints_before is not None:
                plan.append(
                    (
                        "checkpoints",
                        f"checkpoints WHERE task_id IN ({finished(checkpoints_before)})",
                        self.TERMINAL,
                    )
                )
            if events_before is not None:
                guard = "" if published_upto is None else f" AND position <= {int(published_upto)}"
                plan.append(
                    (
                        "events",
                        f"events WHERE task_id IN ({finished(events_before)}){guard}",
                        self.TERMINAL,
                    )
                )
            if tasks_before is not None:
                sub = finished(tasks_before)
                guard = "" if published_upto is None else f" AND position <= {int(published_upto)}"
                # A task goes with everything recorded about it.
                plan += [
                    ("checkpoints", f"checkpoints WHERE task_id IN ({sub})", self.TERMINAL),
                    ("actions", f"actions WHERE task_id IN ({sub})", self.TERMINAL),
                    ("events", f"events WHERE task_id IN ({sub}){guard}", self.TERMINAL),
                ]
            if inbox_before is not None:
                plan.append(("inbox", "inbox WHERE received_at < ?", (_ts(inbox_before),)))
            for kind, where, args in plan:
                counts[kind] += db.execute(f"SELECT COUNT(*) FROM {where}", args).fetchone()[0]
                if apply:
                    db.execute(f"DELETE FROM {where}", args)
            if tasks_before is not None:
                where = (
                    f"tasks WHERE status IN ({terminal}) AND updated_at < ? AND NOT EXISTS "
                    "(SELECT 1 FROM events e WHERE e.task_id = tasks.task_id)"
                    if apply
                    else f"tasks WHERE status IN ({terminal}) AND updated_at < ?"
                )
                args = (*self.TERMINAL, _ts(tasks_before))
                counts["tasks"] = db.execute(f"SELECT COUNT(*) FROM {where}", args).fetchone()[0]
                if apply:
                    db.execute(f"DELETE FROM {where}", args)
        return counts

    def stats(self) -> dict[str, Any]:
        """Operational counters for metrics and status (Phase 6). Read-only, cheap."""
        now = self._clock.now()
        with self._lock:
            db = self._db
            by_status = {
                r[0]: r[1] for r in db.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status")
            }
            oldest = db.execute(
                "SELECT MIN(created_at) FROM tasks WHERE status = ?", (TaskStatus.QUEUED.value,)
            ).fetchone()[0]
            expired = db.execute(
                "SELECT COUNT(*) FROM tasks WHERE status = ? AND lease_expires_at < ?",
                (TaskStatus.RUNNING.value, _ts(now)),
            ).fetchone()[0]
            actions = {
                r[0]: r[1]
                for r in db.execute(
                    "SELECT outcome, COUNT(*) FROM actions WHERE outcome IN (?, ?, ?) "
                    "GROUP BY outcome",
                    (
                        ActionOutcome.AWAITING_APPROVAL.value,
                        ActionOutcome.AWAITING_INPUT.value,
                        ActionOutcome.UNKNOWN.value,
                    ),
                )
            }
            last_event = db.execute("SELECT MAX(position) FROM events").fetchone()[0] or 0
            cursor = db.execute(
                "SELECT position FROM publish_cursors WHERE name = 'backbone'"
            ).fetchone()
            failures = db.execute("SELECT COUNT(*) FROM publish_failures").fetchone()[0]
            inbox = {
                r[0]: r[1]
                for r in db.execute("SELECT outcome, COUNT(*) FROM inbox GROUP BY outcome")
            }
        oldest_age = 0.0
        if oldest:
            oldest_age = max(0.0, (now - _parse_ts(oldest)).total_seconds())  # type: ignore[operator]
        return {
            "tasks": {s.value: by_status.get(s.value, 0) for s in TaskStatus},
            "oldest_queued_seconds": oldest_age,
            "expired_leases": expired,
            "awaiting_approval": actions.get(ActionOutcome.AWAITING_APPROVAL.value, 0),
            "awaiting_input": actions.get(ActionOutcome.AWAITING_INPUT.value, 0),
            "uncertain_actions": actions.get(ActionOutcome.UNKNOWN.value, 0),
            "events": last_event,
            "publish_lag": None if cursor is None else last_event - cursor[0],
            "publish_failures": failures,
            "deliveries": inbox,
        }

    def claim(self, worker_id: str, lease_seconds: float, capacity: Capacity) -> Lease | None:
        now = self._clock.now()
        with self._tx() as db:
            running = {
                r["capacity_class"]: r["n"]
                for r in db.execute(
                    "SELECT capacity_class, COUNT(*) AS n FROM tasks WHERE status = ? "
                    "GROUP BY capacity_class",
                    (TaskStatus.RUNNING.value,),
                )
            }
            total = sum(running.values())
            if total >= capacity.max_concurrent:
                return None
            classes = ["director"]
            if (
                running.get("standard", 0)
                < capacity.max_concurrent - capacity.reserved_for_directors
            ):
                classes.append("standard")
            marks = ",".join("?" for _ in classes)
            row = db.execute(
                f"SELECT task_id FROM tasks WHERE status = ? AND capacity_class IN ({marks}) "
                "ORDER BY priority DESC, queue_seq ASC LIMIT 1",
                (TaskStatus.QUEUED.value, *classes),
            ).fetchone()
            if row is None:
                return None
            expires = now + timedelta(seconds=lease_seconds)
            db.execute(
                "UPDATE tasks SET status = ?, status_reason = NULL, lease_owner = ?, "
                "lease_token = lease_token + 1, lease_expires_at = ?, attempts = attempts + 1, "
                "updated_at = ?, version = version + 1 WHERE task_id = ?",
                (TaskStatus.RUNNING.value, worker_id, _ts(expires), _ts(now), row["task_id"]),
            )
            task = _record(
                db.execute("SELECT * FROM tasks WHERE task_id = ?", (row["task_id"],)).fetchone()
            )
            token = db.execute(
                "SELECT lease_token FROM tasks WHERE task_id = ?", (row["task_id"],)
            ).fetchone()[0]
        return Lease(task.task_id, worker_id, token, expires, task)

    def renew(self, lease: Lease, lease_seconds: float) -> Lease:
        now = self._clock.now()
        expires = now + timedelta(seconds=lease_seconds)
        with self._tx() as db:
            self._fence(db, lease)
            db.execute(
                "UPDATE tasks SET lease_expires_at = ?, updated_at = ? WHERE task_id = ?",
                (_ts(expires), _ts(now), str(lease.task_id)),
            )
        return Lease(lease.task_id, lease.worker_id, lease.token, expires, lease.task)

    def requeue_expired(self, max_attempts: int) -> list[UUID]:
        now = self._now()
        moved: list[UUID] = []
        with self._tx() as db:
            rows = db.execute(
                "SELECT task_id, attempts FROM tasks WHERE status = ? AND lease_expires_at < ?",
                (TaskStatus.RUNNING.value, now),
            ).fetchall()
            for r in rows:
                if r["attempts"] >= max_attempts:
                    status, reason = TaskStatus.PAUSED, "lease_expired_repeatedly"
                else:
                    status, reason = TaskStatus.QUEUED, "lease_expired"
                db.execute(
                    "UPDATE tasks SET status = ?, status_reason = ?, lease_owner = NULL, "
                    "lease_expires_at = NULL, updated_at = ?, version = version + 1 "
                    "WHERE task_id = ?",
                    (status.value, reason, now, r["task_id"]),
                )
                moved.append(UUID(r["task_id"]))
        return moved

    def defer(
        self, lease: Lease, reason: str, *, refund: bool = True, max_attempts: int | None = None
    ) -> TaskRecord:
        with self._tx() as db:
            self._fence(db, lease)
            row = db.execute(
                "SELECT attempts FROM tasks WHERE task_id = ?", (str(lease.task_id),)
            ).fetchone()
            attempts = max(row["attempts"] - 1, 0) if refund else row["attempts"]
            status = TaskStatus.QUEUED
            if not refund and max_attempts is not None and attempts >= max_attempts:
                # Deferred again and again with the infrastructure reporting healthy:
                # something is wrong with this task's workers; a person looks.
                status, reason = TaskStatus.PAUSED, f"{reason}_repeatedly"
            db.execute(
                "UPDATE tasks SET status = ?, status_reason = ?, lease_owner = NULL, "
                "lease_expires_at = NULL, attempts = ?, updated_at = ?, "
                "version = version + 1 WHERE task_id = ?",
                (status.value, reason, attempts, self._now(), str(lease.task_id)),
            )
        return self.get(lease.task_id)

    def finish(self, lease: Lease, result: Result) -> TaskRecord:
        if result.status in (TaskStatus.QUEUED, TaskStatus.RUNNING):
            raise InvalidTransition(f"cannot finish with status {result.status.value}")
        reason = result.failure_report.reason if result.failure_report else None
        with self._tx() as db:
            self._fence(db, lease)
            db.execute(
                "UPDATE tasks SET status = ?, status_reason = ?, result_json = ?, "
                "lease_owner = NULL, lease_expires_at = NULL, control = ?, updated_at = ?, "
                "version = version + 1 WHERE task_id = ?",
                (
                    result.status.value,
                    reason,
                    result.model_dump_json(),
                    Control.NONE.value,
                    self._now(),
                    str(lease.task_id),
                ),
            )
        return self.get(lease.task_id)

    # ----------------------------------------------------- director controls

    def set_priority(self, task_id: UUID, priority: Priority) -> TaskRecord:
        with self._tx() as db:
            self._require(db, task_id)
            db.execute(
                "UPDATE tasks SET priority = ?, updated_at = ?, version = version + 1 "
                "WHERE task_id = ?",
                (int(priority), self._now(), str(task_id)),
            )
        return self.get(task_id)

    def request_control(self, task_id: UUID, control: Control) -> TaskRecord:
        with self._tx() as db:
            row = self._require(db, task_id)
            status = TaskStatus(row["status"])
            if status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED):
                raise InvalidTransition(f"task {task_id} is already {status.value}")
            cancelling = control in (Control.CANCEL, Control.CANCEL_IMMEDIATE)
            if status is not TaskStatus.RUNNING and cancelling:
                # Nothing is executing: cancel directly. Completed effects stay in the ledger.
                db.execute(
                    "UPDATE tasks SET status = ?, status_reason = 'cancelled', control = ?, "
                    "updated_at = ?, version = version + 1 WHERE task_id = ?",
                    (TaskStatus.CANCELLED.value, Control.NONE.value, self._now(), str(task_id)),
                )
            elif status is TaskStatus.QUEUED and control is Control.PAUSE:
                db.execute(
                    "UPDATE tasks SET status = ?, status_reason = 'director_pause', "
                    "updated_at = ?, version = version + 1 WHERE task_id = ?",
                    (TaskStatus.PAUSED.value, self._now(), str(task_id)),
                )
            elif status is TaskStatus.RUNNING:
                db.execute(
                    "UPDATE tasks SET control = ?, updated_at = ?, version = version + 1 "
                    "WHERE task_id = ?",
                    (control.value, self._now(), str(task_id)),
                )
            elif control is not Control.NONE:
                raise InvalidTransition(f"cannot {control.value} a {status.value} task")
        return self.get(task_id)

    def control(self, task_id: UUID) -> Control:
        with self._lock:
            row = self._db.execute(
                "SELECT control FROM tasks WHERE task_id = ?", (str(task_id),)
            ).fetchone()
        if row is None:
            raise TaskNotFound(f"no task {task_id}")
        return Control(row["control"])

    def resume(self, task_id: UUID, extension: BudgetExtension) -> TaskRecord:
        with self._tx() as db:
            row = self._require(db, task_id)
            if row["status"] != TaskStatus.PAUSED.value:
                raise InvalidTransition(f"only paused tasks can be resumed ({row['status']})")
            unresolved = db.execute(
                "SELECT sequence FROM actions WHERE task_id = ? AND outcome = ?",
                (str(task_id), ActionOutcome.UNKNOWN.value),
            ).fetchall()
            if unresolved:
                seqs = ", ".join(str(r[0]) for r in unresolved)
                raise InvalidTransition(f"resolve uncertain action(s) {seqs} before resuming")
            waiting = db.execute(
                "SELECT sequence FROM actions WHERE task_id = ? AND outcome = ?",
                (str(task_id), ActionOutcome.AWAITING_APPROVAL.value),
            ).fetchall()
            if waiting:
                seqs = ", ".join(str(r[0]) for r in waiting)
                raise InvalidTransition(f"approve or deny action(s) {seqs} before resuming")
            asking = db.execute(
                "SELECT sequence FROM actions WHERE task_id = ? AND outcome = ?",
                (str(task_id), ActionOutcome.AWAITING_INPUT.value),
            ).fetchall()
            if asking:
                seqs = ", ".join(str(r[0]) for r in asking)
                raise InvalidTransition(f"answer question(s) {seqs} before resuming")
            db.execute(
                "UPDATE tasks SET status = ?, status_reason = 'resumed', control = ?, "
                "extra_steps = extra_steps + ?, extra_tool_calls = extra_tool_calls + ?, "
                "extra_tokens = extra_tokens + ?, attempts = 0, updated_at = ?, "
                "version = version + 1 WHERE task_id = ?",
                (
                    TaskStatus.QUEUED.value,
                    Control.NONE.value,
                    extension.steps,
                    extension.tool_calls,
                    extension.tokens,
                    self._now(),
                    str(task_id),
                ),
            )
        return self.get(task_id)

    def resolve_action(
        self,
        task_id: UUID,
        sequence: int,
        outcome: Literal["succeeded", "failed"],
        *,
        resolved_by: str,
        note: str,
    ) -> StoredAction:
        if outcome not in ("succeeded", "failed"):
            raise InvalidTransition("an action can only be resolved as succeeded or failed")
        if not note.strip():
            raise InvalidTransition("resolution needs a note with the evidence")
        require_human(resolved_by, "a resolution")
        with self._tx() as db:
            task = self._require(db, task_id)
            if task["status"] != TaskStatus.PAUSED.value:
                raise InvalidTransition("actions can only be resolved while the task is paused")
            row = db.execute(
                "SELECT * FROM actions WHERE task_id = ? AND sequence = ?",
                (str(task_id), sequence),
            ).fetchone()
            if row is None:
                raise TaskNotFound(f"task {task_id} has no action {sequence}")
            if row["outcome"] != ActionOutcome.UNKNOWN.value:
                raise InvalidTransition(f"action {sequence} is {row['outcome']}, not unknown")
            db.execute(
                "UPDATE actions SET outcome = ?, detail = ?, resolved_by = ? "
                "WHERE task_id = ? AND sequence = ?",
                (outcome, f"resolved: {note}", resolved_by, str(task_id), sequence),
            )
            updated = db.execute(
                "SELECT * FROM actions WHERE task_id = ? AND sequence = ?",
                (str(task_id), sequence),
            ).fetchone()
        return _action(updated)

    def decide_approval(
        self,
        task_id: UUID,
        sequence: int,
        approved: bool,
        *,
        decided_by: str,
        note: str,
    ) -> StoredAction:
        require_human(decided_by, "an approval decision")
        if not note.strip():
            raise InvalidTransition("an approval decision needs a note")
        with self._tx() as db:
            task = self._require(db, task_id)
            if task["status"] != TaskStatus.PAUSED.value:
                raise InvalidTransition("approvals can only be decided while the task is paused")
            row = db.execute(
                "SELECT * FROM actions WHERE task_id = ? AND sequence = ?",
                (str(task_id), sequence),
            ).fetchone()
            if row is None:
                raise TaskNotFound(f"task {task_id} has no action {sequence}")
            if row["outcome"] != ActionOutcome.AWAITING_APPROVAL.value:
                raise InvalidTransition(
                    f"action {sequence} is {row['outcome']}, not awaiting approval"
                )
            outcome = ActionOutcome.APPROVED if approved else ActionOutcome.DENIED
            verb = "approved" if approved else "denied"
            db.execute(
                "UPDATE actions SET outcome = ?, detail = ?, resolved_by = ? "
                "WHERE task_id = ? AND sequence = ?",
                (
                    outcome.value,
                    f"{verb} by {decided_by}: {note}",
                    decided_by,
                    str(task_id),
                    sequence,
                ),
            )
            updated = db.execute(
                "SELECT * FROM actions WHERE task_id = ? AND sequence = ?",
                (str(task_id), sequence),
            ).fetchone()
        return _action(updated)

    def answer_input(
        self, task_id: UUID, sequence: int, answer: str, *, answered_by: str
    ) -> StoredAction:
        require_human(answered_by, "an answer")
        if not answer.strip():
            raise InvalidTransition("an answer cannot be empty")
        with self._tx() as db:
            task = self._require(db, task_id)
            if task["status"] != TaskStatus.PAUSED.value:
                raise InvalidTransition("questions can only be answered while the task is paused")
            row = db.execute(
                "SELECT * FROM actions WHERE task_id = ? AND sequence = ?",
                (str(task_id), sequence),
            ).fetchone()
            if row is None:
                raise TaskNotFound(f"task {task_id} has no action {sequence}")
            if row["outcome"] != ActionOutcome.AWAITING_INPUT.value:
                raise InvalidTransition(
                    f"action {sequence} is {row['outcome']}, not waiting for an answer"
                )
            question = None if row["output_json"] is None else json.loads(row["output_json"])
            output = {"question": question, "answer": answer, "answered_by": answered_by}
            db.execute(
                "UPDATE actions SET outcome = ?, detail = ?, output_json = ?, resolved_by = ? "
                "WHERE task_id = ? AND sequence = ?",
                (
                    ActionOutcome.SUCCEEDED.value,
                    f"answered by {answered_by}",
                    json.dumps(output, default=str),
                    answered_by,
                    str(task_id),
                    sequence,
                ),
            )
            updated = db.execute(
                "SELECT * FROM actions WHERE task_id = ? AND sequence = ?",
                (str(task_id), sequence),
            ).fetchone()
        return _action(updated)

    def pending_inputs(self) -> list[tuple[UUID, StoredAction]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM actions WHERE outcome = ? ORDER BY recorded_at, task_id, sequence",
                (ActionOutcome.AWAITING_INPUT.value,),
            ).fetchall()
        return [(UUID(r["task_id"]), _action(r)) for r in rows]

    def pending_approvals(self) -> list[tuple[UUID, StoredAction]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM actions WHERE outcome = ? ORDER BY recorded_at, task_id, sequence",
                (ActionOutcome.AWAITING_APPROVAL.value,),
            ).fetchall()
        return [(UUID(r["task_id"]), _action(r)) for r in rows]

    # ---------------------------------------------------------------- journal

    def record_action(self, lease: Lease, action: StoredAction) -> None:
        r = action.record
        with self._tx() as db:
            self._fence(db, lease)
            db.execute(
                "INSERT INTO actions (task_id, sequence, action_id, tool, side_effect, "
                "idempotency_key, outcome, detail, arguments_json, output_json, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (task_id, sequence) DO UPDATE SET outcome = excluded.outcome, "
                "detail = excluded.detail, output_json = excluded.output_json, "
                "recorded_at = excluded.recorded_at",
                (
                    str(lease.task_id),
                    r.sequence,
                    str(r.action_id),
                    r.tool,
                    int(r.side_effect),
                    r.idempotency_key,
                    r.outcome.value,
                    r.detail,
                    json.dumps(action.arguments, default=str),
                    None if action.output is None else json.dumps(action.output, default=str),
                    self._now(),
                ),
            )

    def actions(self, task_id: UUID) -> list[StoredAction]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM actions WHERE task_id = ? ORDER BY sequence", (str(task_id),)
            ).fetchall()
        return [_action(r) for r in rows]

    def save_checkpoint(self, lease: Lease, checkpoint: Checkpoint) -> None:
        with self._tx() as db:
            self._fence(db, lease)
            db.execute(
                "INSERT INTO checkpoints (task_id, sequence, checkpoint_json, created_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (task_id, sequence) DO UPDATE SET "
                "checkpoint_json = excluded.checkpoint_json, created_at = excluded.created_at",
                (
                    str(lease.task_id),
                    checkpoint.sequence,
                    checkpoint.model_dump_json(),
                    self._now(),
                ),
            )

    def latest_checkpoint(self, task_id: UUID) -> Checkpoint | None:
        with self._lock:
            row = self._db.execute(
                "SELECT checkpoint_json FROM checkpoints WHERE task_id = ? "
                "ORDER BY sequence DESC LIMIT 1",
                (str(task_id),),
            ).fetchone()
        return None if row is None else Checkpoint.model_validate_json(row[0])

    # ----------------------------------------------------------------- events

    def append_event(self, event: Event) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT INTO events (event_id, task_id, event_type, event_json) "
                "VALUES (?, ?, ?, ?)",
                (
                    str(event.event_id),
                    str(event.task_id),
                    event.event_type,
                    event.model_dump_json(),
                ),
            )

    def events_after(self, position: int, limit: int = 100) -> list[tuple[int, Event]]:
        """Journal events after ``position``, oldest first, with their positions."""
        with self._lock:
            rows = self._db.execute(
                "SELECT position, event_json FROM events WHERE position > ? "
                "ORDER BY position LIMIT ?",
                (position, limit),
            ).fetchall()
        return [(r[0], Event.model_validate_json(r[1])) for r in rows]

    # ------------------------------------------------- integration state (ADR-41)

    def publish_cursor(self, name: str) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT position FROM publish_cursors WHERE name = ?", (name,)
            ).fetchone()
        return 0 if row is None else int(row[0])

    def advance_publish_cursor(self, name: str, position: int) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT INTO publish_cursors (name, position, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT (name) DO UPDATE SET position = MAX(position, excluded.position), "
                "updated_at = excluded.updated_at",
                (name, position, self._now()),
            )

    def record_publish_failure(self, name: str, position: int, event_id: str, error: str) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT OR REPLACE INTO publish_failures "
                "(name, position, event_id, error, recorded_at) VALUES (?, ?, ?, ?, ?)",
                (name, position, event_id, error[:2_000], self._now()),
            )

    def publish_failures(self, name: str) -> list[tuple[int, str, str]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT position, event_id, error FROM publish_failures WHERE name = ? "
                "ORDER BY position",
                (name,),
            ).fetchall()
        return [(r[0], r[1], r[2]) for r in rows]

    def inbox_seen(self, event_id: str) -> tuple[str, str, UUID | None] | None:
        """(outcome, detail, task_id) of an already-received delivery, or ``None``."""
        with self._lock:
            row = self._db.execute(
                "SELECT outcome, detail, task_id FROM inbox WHERE event_id = ?", (event_id,)
            ).fetchone()
        if row is None:
            return None
        return row[0], row[1], None if row[2] is None else UUID(row[2])

    def record_inbox(
        self,
        event_id: str,
        event_type: str,
        source_service: str,
        outcome: str,
        detail: str,
        task_id: UUID | None = None,
    ) -> bool:
        """Remember a delivery. ``False`` if it was already recorded."""
        with self._tx() as db:
            cur = db.execute(
                "INSERT INTO inbox (event_id, event_type, source_service, outcome, detail, "
                "task_id, received_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (event_id) DO NOTHING",
                (
                    event_id,
                    event_type,
                    source_service,
                    outcome,
                    detail[:2_000],
                    None if task_id is None else str(task_id),
                    self._now(),
                ),
            )
            return cur.rowcount == 1

    def events(self, task_id: UUID) -> list[Event]:
        with self._lock:
            rows = self._db.execute(
                "SELECT event_json FROM events WHERE task_id = ? ORDER BY position",
                (str(task_id),),
            ).fetchall()
        return [Event.model_validate_json(r[0]) for r in rows]

    # ---------------------------------------------------------------- helpers

    def _now(self) -> str:
        return _ts(self._clock.now())

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            else:
                self._db.execute("COMMIT")

    @staticmethod
    def _require(db: sqlite3.Connection, task_id: UUID) -> sqlite3.Row:
        row = db.execute("SELECT * FROM tasks WHERE task_id = ?", (str(task_id),)).fetchone()
        if row is None:
            raise TaskNotFound(f"no task {task_id}")
        return row

    def _fence(self, db: sqlite3.Connection, lease: Lease) -> None:
        row = db.execute(
            "SELECT status, lease_owner, lease_token, lease_expires_at FROM tasks "
            "WHERE task_id = ?",
            (str(lease.task_id),),
        ).fetchone()
        if (
            row is None
            or row["status"] != TaskStatus.RUNNING.value
            or row["lease_owner"] != lease.worker_id
            or row["lease_token"] != lease.token
        ):
            raise LeaseLost(f"worker {lease.worker_id} no longer holds task {lease.task_id}")


def _record(row: sqlite3.Row) -> TaskRecord:
    return TaskRecord(
        task_id=UUID(row["task_id"]),
        director_id=row["director_id"],
        status=TaskStatus(row["status"]),
        status_reason=row["status_reason"],
        priority=Priority(row["priority"]),
        capacity_class=row["capacity_class"],
        attempts=row["attempts"],
        contract=TaskContract.model_validate_json(row["contract_json"]),
        result=None
        if row["result_json"] is None
        else Result.model_validate_json(row["result_json"]),
        control=Control(row["control"]),
        extension=BudgetExtension(
            steps=row["extra_steps"],
            tool_calls=row["extra_tool_calls"],
            tokens=row["extra_tokens"],
        ),
        lease_owner=row["lease_owner"],
        lease_expires_at=_parse_ts(row["lease_expires_at"]),
        created_at=_parse_ts(row["created_at"]),  # type: ignore[arg-type]
        updated_at=_parse_ts(row["updated_at"]),  # type: ignore[arg-type]
        version=row["version"],
    )


def _action(row: sqlite3.Row) -> StoredAction:
    record = ActionRecord(
        action_id=UUID(row["action_id"]),
        sequence=row["sequence"],
        tool=row["tool"],
        side_effect=SideEffectLevel(row["side_effect"]),
        idempotency_key=row["idempotency_key"],
        outcome=ActionOutcome(row["outcome"]),
        detail=row["detail"],
    )
    output = None if row["output_json"] is None else json.loads(row["output_json"])
    return StoredAction(record, json.loads(row["arguments_json"]), output)
