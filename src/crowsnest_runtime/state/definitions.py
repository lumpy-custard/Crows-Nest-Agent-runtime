"""Durable agent definition registry and activation workflow (FR02, ADR-05, ADR-30, ADR-40).

    propose -> (evaluate)* -> approve -> activate -> retire
                           \\-> reject

* Definitions are immutable: a change is a new version.
* An approval needs the latest evaluation of that version to have passed, to
  have been produced for exactly the stored content (digest) and to include a
  security case. Approvals, rejections, activations and retirements are
  recorded by people only; agents may only propose.
* Every step is kept in an append-only history.

It shares the task store's database file and migrations, and implements
:class:`~crowsnest_runtime.registry.definitions.DefinitionSource` for the loop.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..core.ports import Clock, SystemClock
from ..evaluation.report import EvaluationReport
from ..registry.definitions import AgentDefinition, DefinitionStatus, DefinitionUnavailable
from ..registry.digest import definition_digest
from .sqlite import _parse_ts, _ts, apply_migrations
from .store import InvalidTransition, StoreError, require_human


class DefinitionNotFound(StoreError):
    pass


@dataclass(frozen=True)
class DefinitionRecord:
    definition: AgentDefinition
    digest: str
    status: DefinitionStatus
    proposed_by: str
    rationale: str
    created_at: datetime
    updated_at: datetime
    latest_evaluation: EvaluationReport | None


@dataclass(frozen=True)
class HistoryEntry:
    action: str
    actor: str
    note: str
    at: datetime


class SQLiteDefinitionRegistry:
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

    def migrate(self) -> None:
        with self._tx() as db:
            apply_migrations(db, self._now())

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ----------------------------------------------------------- workflow

    def propose(
        self, definition: AgentDefinition, *, proposed_by: str, rationale: str = ""
    ) -> DefinitionRecord:
        """Record a new version as a draft. Agents may propose; nothing more."""
        if not proposed_by.strip():
            raise InvalidTransition("a proposal needs a proposer")
        now = self._now()
        with self._tx() as db:
            if self._row(db, definition.name, definition.version) is not None:
                raise InvalidTransition(
                    f"{definition.name} v{definition.version} already exists; "
                    "definitions are immutable, propose a new version"
                )
            db.execute(
                "INSERT INTO definitions (name, version, digest, definition_json, status, "
                "proposed_by, rationale, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    definition.name,
                    definition.version,
                    definition_digest(definition),
                    definition.model_dump_json(),
                    DefinitionStatus.DRAFT.value,
                    proposed_by,
                    rationale,
                    now,
                    now,
                ),
            )
            self._history(
                db, definition.name, definition.version, "proposed", proposed_by, rationale
            )
        return self.get(definition.name, definition.version)

    def record_evaluation(self, report: EvaluationReport, *, recorded_by: str) -> DefinitionRecord:
        with self._tx() as db:
            row = self._require(db, report.agent, report.version)
            if row["status"] != DefinitionStatus.DRAFT.value:
                raise InvalidTransition(
                    f"only drafts are evaluated; {report.agent} v{report.version} "
                    f"is {row['status']}"
                )
            if report.definition_digest != row["digest"]:
                raise InvalidTransition("the report was produced for different definition content")
            db.execute(
                "INSERT INTO evaluations (name, version, definition_digest, suite, suite_digest, "
                "passed, report_json, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    report.agent,
                    report.version,
                    report.definition_digest,
                    report.suite,
                    report.suite_digest,
                    int(report.passed),
                    report.model_dump_json(),
                    self._now(),
                ),
            )
            verdict = "passed" if report.passed else "failed"
            self._history(
                db,
                report.agent,
                report.version,
                f"evaluation_{verdict}",
                recorded_by,
                f"suite {report.suite} ({report.suite_digest[:19]})",
            )
        return self.get(report.agent, report.version)

    def approve(self, name: str, version: int, *, approver: str, note: str) -> DefinitionRecord:
        require_human(approver, "an approval")
        if not note.strip():
            raise InvalidTransition("an approval needs a note")
        with self._tx() as db:
            row = self._require(db, name, version)
            if row["status"] != DefinitionStatus.DRAFT.value:
                raise InvalidTransition(f"cannot approve a {row['status']} definition")
            report = self._latest_report(db, name, version)
            if report is None:
                raise InvalidTransition("approval requires an evaluation")
            definition = AgentDefinition.model_validate_json(row["definition_json"])
            problem = report.supports(definition)
            if problem:
                raise InvalidTransition(f"approval requires a passing evaluation: {problem}")
            self._set_status(db, name, version, DefinitionStatus.APPROVED)
            self._history(db, name, version, "approved", approver, note)
        return self.get(name, version)

    def reject(self, name: str, version: int, *, by: str, note: str) -> DefinitionRecord:
        require_human(by, "a rejection")
        with self._tx() as db:
            row = self._require(db, name, version)
            if row["status"] not in (DefinitionStatus.DRAFT.value, DefinitionStatus.APPROVED.value):
                raise InvalidTransition(f"cannot reject a {row['status']} definition")
            self._set_status(db, name, version, DefinitionStatus.REJECTED)
            self._history(db, name, version, "rejected", by, note)
        return self.get(name, version)

    def activate(self, name: str, version: int, *, by: str, note: str = "") -> DefinitionRecord:
        require_human(by, "an activation")
        with self._tx() as db:
            row = self._require(db, name, version)
            if row["status"] != DefinitionStatus.APPROVED.value:
                raise InvalidTransition(
                    f"only approved definitions can be activated ({name} v{version} is "
                    f"{row['status']})"
                )
            # Defence in depth: the content must still match what was evaluated.
            definition = AgentDefinition.model_validate_json(row["definition_json"])
            report = self._latest_report(db, name, version)
            if report is None or report.supports(definition) is not None:
                raise InvalidTransition("the approved evaluation no longer matches this definition")
            self._set_status(db, name, version, DefinitionStatus.ACTIVE)
            self._history(db, name, version, "activated", by, note)
        return self.get(name, version)

    def retire(self, name: str, version: int, *, by: str, note: str) -> DefinitionRecord:
        require_human(by, "a retirement")
        with self._tx() as db:
            row = self._require(db, name, version)
            if row["status"] not in (
                DefinitionStatus.ACTIVE.value,
                DefinitionStatus.APPROVED.value,
            ):
                raise InvalidTransition(f"cannot retire a {row['status']} definition")
            self._set_status(db, name, version, DefinitionStatus.RETIRED)
            self._history(db, name, version, "retired", by, note)
        return self.get(name, version)

    # -------------------------------------------------------------- reads

    def resolve_active(self, name: str, version: int) -> AgentDefinition:
        with self._lock:
            row = self._db.execute(
                "SELECT status, digest, definition_json FROM definitions "
                "WHERE name = ? AND version = ?",
                (name, version),
            ).fetchone()
        if row is None:
            raise DefinitionUnavailable(f"{name} v{version} is not registered")
        if row["status"] != DefinitionStatus.ACTIVE.value:
            raise DefinitionUnavailable(f"{name} v{version} is {row['status']}, not active")
        definition = AgentDefinition.model_validate_json(row["definition_json"])
        if definition_digest(definition) != row["digest"]:
            # Stored content was altered outside the workflow: refuse to run it.
            raise DefinitionUnavailable(f"{name} v{version} does not match its approved digest")
        return definition

    def get(self, name: str, version: int) -> DefinitionRecord:
        with self._lock:
            row = self._row(self._db, name, version)
            if row is None:
                raise DefinitionNotFound(f"{name} v{version} is not registered")
            report = self._latest_report(self._db, name, version)
        return _record(row, report)

    def list(self) -> list[DefinitionRecord]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM definitions ORDER BY name, version").fetchall()
            return [
                _record(r, self._latest_report(self._db, r["name"], r["version"])) for r in rows
            ]

    def history(self, name: str, version: int) -> list[HistoryEntry]:
        with self._lock:
            rows = self._db.execute(
                "SELECT action, actor, note, at FROM definition_history "
                "WHERE name = ? AND version = ? ORDER BY entry_id",
                (name, version),
            ).fetchall()
        return [HistoryEntry(r["action"], r["actor"], r["note"], _parse_ts(r["at"])) for r in rows]  # type: ignore[arg-type]

    # ------------------------------------------------------------ helpers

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
    def _row(db: sqlite3.Connection, name: str, version: int) -> sqlite3.Row | None:
        return db.execute(
            "SELECT * FROM definitions WHERE name = ? AND version = ?", (name, version)
        ).fetchone()

    def _require(self, db: sqlite3.Connection, name: str, version: int) -> sqlite3.Row:
        row = self._row(db, name, version)
        if row is None:
            raise DefinitionNotFound(f"{name} v{version} is not registered")
        return row

    @staticmethod
    def _latest_report(db: sqlite3.Connection, name: str, version: int) -> EvaluationReport | None:
        row = db.execute(
            "SELECT report_json FROM evaluations WHERE name = ? AND version = ? "
            "ORDER BY evaluation_id DESC LIMIT 1",
            (name, version),
        ).fetchone()
        return None if row is None else EvaluationReport.model_validate_json(row[0])

    def _set_status(
        self, db: sqlite3.Connection, name: str, version: int, status: DefinitionStatus
    ) -> None:
        db.execute(
            "UPDATE definitions SET status = ?, updated_at = ? WHERE name = ? AND version = ?",
            (status.value, self._now(), name, version),
        )

    def _history(
        self, db: sqlite3.Connection, name: str, version: int, action: str, actor: str, note: str
    ) -> None:
        db.execute(
            "INSERT INTO definition_history (name, version, action, actor, note, at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (name, version, action, actor, note, self._now()),
        )


def _record(row: sqlite3.Row, report: EvaluationReport | None) -> DefinitionRecord:
    return DefinitionRecord(
        definition=AgentDefinition.model_validate_json(row["definition_json"]),
        digest=row["digest"],
        status=DefinitionStatus(row["status"]),
        proposed_by=row["proposed_by"],
        rationale=row["rationale"],
        created_at=_parse_ts(row["created_at"]),  # type: ignore[arg-type]
        updated_at=_parse_ts(row["updated_at"]),  # type: ignore[arg-type]
        latest_evaluation=report,
    )
