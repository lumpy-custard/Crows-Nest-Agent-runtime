"""Requests from directors through Backbone (FR01, FR14, FR15, ADR-41).

Backbone delivers subscribed events by POSTing them to this endpoint, at least
once. Every delivery is recorded by its Backbone event id before it is acted on,
so a repeat is answered without acting twice.

Accepted request types (event version 1):

* ``agent-runtime.task.requested``: ``{"contract": <task contract>, "capacity_class"?}``
* ``agent-runtime.task.control-requested``: pause, cancel, cancel_immediately,
  resume (with optional budget extension) or set_priority
* ``agent-runtime.human-input.provided``: a person's answer to an agent's question
* ``agent-runtime.approval.decided``: a person's approval decision. Off unless
  ``accept_remote_approvals`` is set (see ADR-41: Backbone deliveries are not
  authenticated, so a remote approval is only as trustworthy as the network).

Each source service maps to one director. A director may only submit tasks in
its own name and control its own tasks. Anything else is rejected, recorded,
and reported back as ``agent-runtime.request.rejected``. Contracts are
validated exactly as for local submissions, and the policy gate still caps
everything they ask for.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..core.contracts import Event, PriorityLevel, TaskContract
from ..core.journal import Control
from ..core.ports import Clock, SystemClock
from ..state.store import BudgetExtension, StoreError, TaskStore

log = logging.getLogger(__name__)

TASK_REQUESTED = "agent-runtime.task.requested"
CONTROL_REQUESTED = "agent-runtime.task.control-requested"
INPUT_PROVIDED = "agent-runtime.human-input.provided"
APPROVAL_DECIDED = "agent-runtime.approval.decided"
CONSUMED = (TASK_REQUESTED, CONTROL_REQUESTED, INPUT_PROVIDED, APPROVAL_DECIDED)
INTAKE_ACTOR = "agent-runtime:intake"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class IntakeConfig(_Strict):
    host: str = "127.0.0.1"
    port: int = Field(default=8090, ge=0, le=65_535)  # 0: any free port
    path: str = "/v1/deliveries"
    # Backbone source service id -> director id it may act as.
    directors: dict[str, str] = Field(default_factory=dict)
    # False: installed but not activated. New tasks are refused before anything is
    # queued; health, readiness and metrics stay up (ADR-47).
    accept_tasks: bool = True
    accept_remote_approvals: bool = False
    accept_remote_answers: bool = True
    max_body_bytes: int = Field(default=1_000_000, ge=1_024, le=20_000_000)
    read_timeout_seconds: float = Field(default=15.0, gt=0, le=300)


class Delivery(BaseModel):
    """What the Backbone delivery worker POSTs (unknown extra fields are ignored)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    event_id: str = Field(min_length=1, max_length=64)
    event_type: str = Field(min_length=1, max_length=255)
    source_service: str = Field(min_length=1, max_length=255)
    classification: str | None = None
    contains_pii: bool | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    trace_id: str | None = None


class TaskRequest(_Strict):
    contract: TaskContract
    capacity_class: Literal["standard", "director"] = "standard"


class ControlRequest(_Strict):
    task_id: UUID
    action: Literal["pause", "cancel", "cancel_immediately", "resume", "set_priority"]
    priority: PriorityLevel | None = None
    extra_steps: int = Field(default=0, ge=0, le=1_000)
    extra_tool_calls: int = Field(default=0, ge=0, le=1_000)
    extra_model_tokens: int = Field(default=0, ge=0, le=10_000_000)


class InputProvided(_Strict):
    task_id: UUID
    sequence: int = Field(ge=0)
    answer: str = Field(min_length=1, max_length=20_000)
    answered_by: str = Field(min_length=1, max_length=512)


class ApprovalDecided(_Strict):
    task_id: UUID
    sequence: int = Field(ge=0)
    approved: bool
    decided_by: str = Field(min_length=1, max_length=512)
    note: str = Field(min_length=1, max_length=4_000)


class Outcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    outcome: Literal["accepted", "rejected", "duplicate", "ignored"]
    detail: str = ""
    task_id: UUID | None = None


class _Rejected(Exception):
    def __init__(self, detail: str, task_id: UUID | None = None) -> None:
        super().__init__(detail)
        self.task_id = task_id


class DeliveryHandler:
    """Applies deliveries to the task store. Transport-independent, for testing."""

    def __init__(
        self,
        store: TaskStore,
        config: IntakeConfig,
        *,
        clock: Clock | None = None,
        execution: Callable[[], Any] | None = None,
    ) -> None:
        self._store = store
        self._cfg = config
        self._clock = clock or SystemClock()
        self._lock = threading.Lock()
        # ADR-48: returns the execution status (``.available``, ``.state``); new
        # tasks are refused while execution is unavailable.
        self._execution = execution

    def set_execution(self, execution: Callable[[], Any] | None) -> None:
        self._execution = execution

    def handle(self, delivery: Delivery) -> Outcome:
        with self._lock:  # one delivery at a time keeps dedupe and effects simple
            seen = self._store.inbox_seen(delivery.event_id)  # type: ignore[attr-defined]
            if seen is not None:
                return Outcome(
                    outcome="duplicate", detail=f"already {seen[0]}: {seen[1]}", task_id=seen[2]
                )
            if delivery.event_type not in CONSUMED:
                outcome = Outcome(outcome="ignored", detail="not a runtime request")
            else:
                try:
                    outcome = self._apply(delivery)
                except _Rejected as exc:
                    outcome = Outcome(outcome="rejected", detail=str(exc), task_id=exc.task_id)
                    self._report_rejection(delivery, outcome)
            self._store.record_inbox(  # type: ignore[attr-defined]
                delivery.event_id,
                delivery.event_type,
                delivery.source_service,
                outcome.outcome,
                outcome.detail,
                outcome.task_id,
            )
            return outcome

    # ------------------------------------------------------------- requests

    def _director(self, delivery: Delivery) -> str:
        director = self._cfg.directors.get(delivery.source_service)
        if director is None:
            raise _Rejected(f"source service '{delivery.source_service}' is not a director")
        return director

    def _apply(self, delivery: Delivery) -> Outcome:
        director = self._director(delivery)
        kind = delivery.event_type
        if kind == TASK_REQUESTED:
            if not self._cfg.accept_tasks:
                raise _Rejected("task intake is disabled by the operator")
            if self._execution is not None:
                status = self._execution()
                if not status.available:
                    # Refused, not queued: the director learns at once and resubmits
                    # later (task ids make resubmission idempotent).
                    raise _Rejected(
                        f"execution_unavailable: the execution infrastructure is "
                        f"{status.state}; resubmit later"
                    )
            req = _parse(TaskRequest, delivery.payload)
            contract = req.contract
            if contract.director_id != director:
                raise _Rejected(
                    f"'{delivery.source_service}' may only submit tasks as director "
                    f"'{director}', not '{contract.director_id}'",
                    contract.task_id,
                )
            try:
                existing = self._store.get(contract.task_id)
            except StoreError:
                existing = None
            if existing is not None:
                # A redelivery after a crash between queueing and recording it.
                if existing.contract == contract and existing.director_id == director:
                    return Outcome(
                        outcome="accepted", detail="already queued", task_id=contract.task_id
                    )
                raise _Rejected(f"task {contract.task_id} already exists", contract.task_id)
            try:
                self._store.enqueue(contract, req.capacity_class)
            except StoreError as exc:
                raise _Rejected(f"cannot queue task: {exc}", contract.task_id) from None
            return Outcome(outcome="accepted", detail="queued", task_id=contract.task_id)

        if kind == CONTROL_REQUESTED:
            ctl = _parse(ControlRequest, delivery.payload)
            self._owned(ctl.task_id, director)
            try:
                record = self._control(ctl)
            except StoreError as exc:
                raise _Rejected(str(exc), ctl.task_id) from None
            return Outcome(
                outcome="accepted",
                detail=f"{ctl.action}: {record.status.value}",
                task_id=ctl.task_id,
            )

        if kind == INPUT_PROVIDED:
            ans = _parse(InputProvided, delivery.payload)
            if not self._cfg.accept_remote_answers:
                raise _Rejected("answers through Backbone are disabled", ans.task_id)
            self._owned(ans.task_id, director)
            try:
                self._store.answer_input(
                    ans.task_id,
                    ans.sequence,
                    ans.answer,
                    answered_by=ans.answered_by,
                )
                self._store.resume(ans.task_id, BudgetExtension())
            except StoreError as exc:
                raise _Rejected(str(exc), ans.task_id) from None
            return Outcome(outcome="accepted", detail="answered; resumed", task_id=ans.task_id)

        # APPROVAL_DECIDED
        dec = _parse(ApprovalDecided, delivery.payload)
        if not self._cfg.accept_remote_approvals:
            raise _Rejected(
                "approvals through Backbone are disabled; approve with the runtime CLI",
                dec.task_id,
            )
        self._owned(dec.task_id, director)
        try:
            self._store.decide_approval(
                dec.task_id,
                dec.sequence,
                dec.approved,
                decided_by=dec.decided_by,
                note=f"{dec.note} (relayed by {delivery.source_service})",
            )
        except StoreError as exc:
            raise _Rejected(str(exc), dec.task_id) from None
        verdict = "approved" if dec.approved else "denied"
        return Outcome(outcome="accepted", detail=verdict, task_id=dec.task_id)

    def _owned(self, task_id: UUID, director: str) -> None:
        try:
            record = self._store.get(task_id)
        except StoreError:
            raise _Rejected(f"unknown task {task_id}", task_id) from None
        if record.director_id != director:
            # Same answer as unknown: do not reveal other directors' tasks.
            raise _Rejected(f"unknown task {task_id}", task_id)

    def _control(self, ctl: ControlRequest):
        if ctl.action == "pause":
            return self._store.request_control(ctl.task_id, Control.PAUSE)
        if ctl.action == "cancel":
            return self._store.request_control(ctl.task_id, Control.CANCEL)
        if ctl.action == "cancel_immediately":
            return self._store.request_control(ctl.task_id, Control.CANCEL_IMMEDIATE)
        if ctl.action == "resume":
            return self._store.resume(
                ctl.task_id,
                BudgetExtension(
                    steps=ctl.extra_steps,
                    tool_calls=ctl.extra_tool_calls,
                    tokens=ctl.extra_model_tokens,
                ),
            )
        if ctl.priority is None:
            raise _Rejected("set_priority needs a priority", ctl.task_id)
        return self._store.set_priority(ctl.task_id, ctl.priority)

    def _report_rejection(self, delivery: Delivery, outcome: Outcome) -> None:
        task_id = outcome.task_id or uuid5(NAMESPACE_URL, f"crowsnest:delivery:{delivery.event_id}")
        now: datetime = self._clock.now()
        self._store.append_event(
            Event(
                event_id=uuid4(),
                task_id=task_id,
                correlation_id=_uuid_or(delivery.trace_id, task_id),
                actor_id=INTAKE_ACTOR,
                timestamp=now,
                sequence=0,
                event_type="request.rejected",
                payload={
                    "request_event_id": delivery.event_id,
                    "request_type": delivery.event_type,
                    "source_service": delivery.source_service,
                    "reason": outcome.detail[:2_000],
                },
            )
        )


def _uuid_or(value: str | None, default: UUID) -> UUID:
    try:
        return UUID(value) if value else default
    except ValueError:
        return default


def _parse(model: type[BaseModel], payload: dict[str, Any]) -> Any:
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'payload'}: {e['msg']}"
            for e in exc.errors()[:5]
        )
        task_id = None
        contract = payload.get("contract") if isinstance(payload, dict) else None
        if isinstance(contract, dict):
            task_id = _uuid_or(str(contract.get("task_id") or ""), None)  # type: ignore[arg-type]
        raise _Rejected(f"invalid request: {problems}", task_id) from None


# ------------------------------------------------------------------- HTTP


def make_server(
    handler: DeliveryHandler,
    config: IntakeConfig,
    *,
    ready: Callable[[], bool] = lambda: True,
    metrics: Callable[[], str] | None = None,
    readiness: Callable[[], tuple[bool, dict[str, Any]]] | None = None,
) -> ThreadingHTTPServer:
    """An HTTP server for Backbone deliveries plus ``/health``, ``/ready`` and ``/metrics``."""

    class _Handler(BaseHTTPRequestHandler):
        server_version = "crowsnest-agent-runtime"
        sys_version = ""
        # A client that stalls (or sends less than its Content-Length) cannot hold
        # a thread: socket reads time out.
        timeout = config.read_timeout_seconds

        def log_message(self, fmt: str, *args: Any) -> None:  # route to logging
            probe = self.path in ("/health", "/ready", "/metrics")
            log.log(logging.DEBUG if probe else logging.INFO, "intake %s", fmt % args)

        def _send(self, status: int, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                self._send(200, {"status": "ok"})
            elif self.path == "/ready":
                if readiness is not None:
                    ok, details = readiness()
                else:
                    ok, details = ready(), {}
                body = {"status": "ready" if ok else "not_ready", **details}
                self._send(200 if ok else 503, body)
            elif self.path == "/metrics" and metrics is not None:
                data = metrics().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self._send(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != config.path:
                self._send(404, {"error": "not_found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length <= 0 or length > config.max_body_bytes:
                self._send(413 if length > 0 else 400, {"error": "bad_length"})
                return
            try:
                raw = self.rfile.read(length)
            except OSError:  # includes the read timeout
                self.close_connection = True
                return
            if len(raw) < length:
                self._send(400, {"error": "truncated_body"})
                return
            try:
                delivery = Delivery.model_validate(json.loads(raw))
            except (ValueError, ValidationError, RecursionError):
                # Malformed or hostile (e.g. deeply nested) bodies are final: a 400
                # stops Backbone redelivering a poison message.
                self._send(400, {"error": "invalid_delivery"})
                return
            try:
                outcome = handler.handle(delivery)
            except Exception:  # noqa: BLE001 - transient: let Backbone retry
                log.exception("delivery %s could not be processed", delivery.event_id)
                self._send(503, {"error": "temporarily_unavailable"})
                return
            # 200 for every recorded outcome: a rejection is final, not retryable.
            self._send(200, outcome.model_dump(mode="json"))

    return _IntakeServer((config.host, config.port), _Handler)


class _IntakeServer(ThreadingHTTPServer):
    # The stdlib default backlog (5) makes bursts of deliveries wait for a TCP
    # SYN retransmit (~1 s); found by the Phase 6 load profile.
    request_queue_size = 128
    daemon_threads = True
