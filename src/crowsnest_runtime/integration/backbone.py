"""Crows Nest Backbone adapter: event and trace publishing (ADR-33, ADR-41).

The runtime keeps its full, redacted audit trail in its own event journal.
Backbone receives only what directors need (ADR-33): task milestones, results,
escalations, approval requests and questions for people. Each is wrapped in a
Backbone event envelope v1 and published with ``POST /v1/events``. A trace
record v1 is published for every finished attempt.

Publishing reads the journal from a durable cursor, so it is at-least-once and
survives restarts. Backbone event ids are the runtime's own event ids, so a
repeat is recognised by Backbone (409) and treated as already published.
Events Backbone refuses permanently are recorded and skipped; transient
failures stop the batch and are retried later, keeping order.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..core.contracts import Event
from ..core.ports import Clock, CredentialBroker, SystemClock
from .connectivity import ConnectivityConfig, require_mutual_tls
from .http import EndpointConfig, JsonHttpClient, ServiceError, raise_for_status

log = logging.getLogger(__name__)

SERVICE_ID = "agent-runtime"
EVENT_VERSION = 1
SUBJECT_TYPE = "agent-runtime.task"

# Runtime event type -> Backbone event type. Everything else stays local.
PUBLISHED: dict[str, str] = {
    "task.started": "agent-runtime.task.started",
    "task.completed": "agent-runtime.task.completed",
    "task.failed": "agent-runtime.task.failed",
    "task.cancelled": "agent-runtime.task.cancelled",
    "task.paused": "agent-runtime.task.paused",
    "task.rejected": "agent-runtime.task.rejected",
    "approval.requested": "agent-runtime.approval.requested",
    "human_input.requested": "agent-runtime.human-input.requested",
    "request.rejected": "agent-runtime.request.rejected",
}
TERMINAL = {"task.completed", "task.failed", "task.cancelled", "task.paused"}

Classification = Literal["public", "internal", "confidential", "restricted"]
TrustZone = Literal["restricted", "boundary", "internet"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SecurityLabels(_Strict):
    classification: Classification = "internal"
    contains_pii: bool = False
    # Task output never leaves for the internet through Backbone events.
    internet_egress: Literal[False] = False


class BackboneConfig(_Strict):
    endpoint: EndpointConfig
    service_id: str = Field(default=SERVICE_ID, pattern=r"^[a-z0-9]+([._-][a-z0-9]+)*$")
    instance: str | None = None
    trust_zone: TrustZone = "restricted"
    security: SecurityLabels = SecurityLabels()
    publish_traces: bool = True
    # Larger deliverables are replaced by a pointer to the runtime's stored result.
    max_payload_bytes: int = Field(default=256_000, ge=1_024, le=10_000_000)
    batch_size: int = Field(default=100, ge=1, le=1_000)
    # false: publish nothing, neither events nor traces. Stage B (connectivity
    # only, ADR-49) configures the endpoint for the connectivity check alone.
    publish: bool = True
    # The mutual-TLS connectivity check (ADR-49). Needs an https endpoint with a
    # CA file and a client certificate.
    connectivity: ConnectivityConfig | None = None

    @model_validator(mode="after")
    def _connectivity_needs_mutual_tls(self) -> BackboneConfig:
        if self.connectivity is not None:
            require_mutual_tls(self.endpoint)
        return self


class PublishState(Protocol):
    def events_after(self, position: int, limit: int = 100) -> list[tuple[int, Event]]: ...

    def publish_cursor(self, name: str) -> int: ...

    def advance_publish_cursor(self, name: str, position: int) -> None: ...

    def record_publish_failure(
        self, name: str, position: int, event_id: str, error: str
    ) -> None: ...


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


class EnvelopeBuilder:
    def __init__(self, config: BackboneConfig, clock: Clock | None = None) -> None:
        self._cfg = config
        self._clock = clock or SystemClock()

    def source(self) -> dict[str, Any]:
        return {
            "service": self._cfg.service_id,
            "instance": self._cfg.instance,
            "trust_zone": self._cfg.trust_zone,
        }

    def envelope(self, event: Event, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "event_id": str(event.event_id),
            "event_type": PUBLISHED[event.event_type],
            "event_version": EVENT_VERSION,
            "occurred_at": _iso(event.timestamp),
            "recorded_at": _iso(self._clock.now()),
            "trace_id": str(event.correlation_id),
            "correlation_id": str(event.correlation_id),
            "causation_id": None if event.causation_id is None else str(event.causation_id),
            "source": self.source(),
            "subject": {"type": SUBJECT_TYPE, "id": str(event.task_id)},
            "security": self._cfg.security.model_dump(),
            "payload": payload,
            "metadata": {
                "runtime_event_type": event.event_type,
                "runtime_sequence": event.sequence,
            },
        }

    def payload(self, event: Event) -> dict[str, Any]:
        payload = {"task_id": str(event.task_id), "actor_id": event.actor_id, **event.payload}
        size = len(json.dumps(payload, default=str).encode("utf-8"))
        if size > self._cfg.max_payload_bytes:
            # Keep the envelope useful and bounded: drop bulky fields, keep the facts.
            for key in ("deliverables", "findings", "arguments", "question"):
                if key in payload:
                    payload[key] = {"omitted": True, "reason": "payload too large", "bytes": size}
            payload["truncated"] = True
        return payload

    def trace(self, event: Event, started_at: datetime | None) -> dict[str, Any]:
        attempt = event.payload.get("attempt_id")
        span = UUID(attempt) if isinstance(attempt, str) else uuid5(event.event_id, "span")
        failed = event.event_type in ("task.failed",)
        return {
            "trace_record_id": str(uuid5(event.event_id, "trace-record")),
            "trace_id": str(event.correlation_id),
            "span_id": str(span),
            "parent_span_id": None,
            "event_id": str(event.event_id),
            "operation": "agent-runtime.task.attempt",
            "status": "error" if failed else "completed",
            "started_at": _iso(started_at or event.timestamp),
            "completed_at": _iso(event.timestamp),
            "source": {
                "service": self._cfg.service_id,
                "instance": self._cfg.instance,
                "trust_zone": self._cfg.trust_zone,
            },
            "security": {
                "classification": self._cfg.security.classification,
                "contains_pii": self._cfg.security.contains_pii,
            },
            "attributes": {
                "task_id": str(event.task_id),
                "outcome": event.event_type.removeprefix("task."),
                "reason": event.payload.get("reason"),
            },
            "error": (
                {"reason": event.payload.get("reason"), "detail": event.payload.get("detail")}
                if failed
                else None
            ),
        }


class BackbonePublisher:
    """Publishes journal milestones to Backbone from a durable cursor."""

    CURSOR = "backbone"

    def __init__(
        self,
        config: BackboneConfig,
        state: PublishState,
        *,
        broker: CredentialBroker | None = None,
        client: JsonHttpClient | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._cfg = config
        self._state = state
        self._client = client or JsonHttpClient(config.endpoint, broker, purpose="backbone-publish")
        self._build = EnvelopeBuilder(config, clock)
        self._started: dict[str, datetime] = {}

    def flush(self) -> int:
        """Publish everything pending. Returns how many events were published.

        Stops at the first transient failure (order is preserved); raises nothing
        for it, so callers can simply call again later.
        """
        published = 0
        while True:
            position = self._state.publish_cursor(self.CURSOR)
            batch = self._state.events_after(position, self._cfg.batch_size)
            if not batch:
                return published
            for pos, event in batch:
                try:
                    if self._publish_one(event):
                        published += 1
                except ServiceError as exc:
                    if exc.transient:
                        log.warning("backbone publish paused: %s", exc)
                        return published
                    log.error("backbone refused event %s: %s", event.event_id, exc)
                    self._state.record_publish_failure(
                        self.CURSOR, pos, str(event.event_id), str(exc)
                    )
                self._state.advance_publish_cursor(self.CURSOR, pos)

    def _publish_one(self, event: Event) -> bool:
        if event.event_type == "task.started":
            attempt = event.payload.get("attempt_id")
            if isinstance(attempt, str):
                self._started[attempt] = event.timestamp
        if event.event_type not in PUBLISHED:
            return False
        envelope = self._build.envelope(event, self._build.payload(event))
        resp = self._client.post("/v1/events", envelope)
        if resp.status != 409:  # 409: Backbone already holds this event id
            raise_for_status(resp, "publish event")
        if self._cfg.publish_traces and event.event_type in TERMINAL:
            attempt = event.payload.get("attempt_id")
            started = self._started.pop(attempt, None) if isinstance(attempt, str) else None
            trace = self._build.trace(event, started)
            resp = self._client.post("/v1/traces", trace)
            if resp.status != 409:
                raise_for_status(resp, "publish trace")
        return True
