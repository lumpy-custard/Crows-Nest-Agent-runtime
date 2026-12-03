"""Event emission with redaction (FR15, ADR-20, ADR-33)."""

from __future__ import annotations

import re
from typing import Any
from uuid import UUID

from .contracts import Event
from .ports import Clock, EventSink

REDACTED = "[REDACTED]"

# Matches credential-like keys ("token", "access_token", "apiKey", "password", "pass")
# but not counters such as "prompt_tokens" or words such as "passed".
_SENSITIVE_KEY = re.compile(
    r"(pass(word|wd|phrase)|(^|[_.-])pass($|[_.-])|secret|(^|[_.-])token($|[_.-])|api[_-]?key|credential|"
    r"authori[sz]ation|cookie|private[_-]?key|session[_-]?id)",
    re.IGNORECASE,
)
_SENSITIVE_VALUE = re.compile(
    r"(-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(sk|pk|ghp|gho|xox[abp])[-_][A-Za-z0-9_-]{8,}|"
    r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,})"
)


def redact(value: Any) -> Any:
    """Return a copy of ``value`` with likely secrets masked.

    Keys that look sensitive have their values replaced wholesale; string
    values that look like credentials are masked wherever they appear.
    """
    if isinstance(value, dict):
        return {
            k: (REDACTED if isinstance(k, str) and _SENSITIVE_KEY.search(k) else redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return _SENSITIVE_VALUE.sub(REDACTED, value)
    return value


class EventEmitter:
    """Builds ordered, redacted events for one task and forwards them to a sink."""

    def __init__(
        self, sink: EventSink, clock: Clock, *, task_id: UUID, correlation_id: UUID, actor_id: str
    ) -> None:
        self._sink = sink
        self._clock = clock
        self._task_id = task_id
        self._correlation_id = correlation_id
        self._actor_id = actor_id
        self._sequence = 0

    def emit(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        causation_id: UUID | None = None,
    ) -> Event:
        event = Event(
            task_id=self._task_id,
            correlation_id=self._correlation_id,
            causation_id=causation_id,
            actor_id=self._actor_id,
            timestamp=self._clock.now(),
            sequence=self._sequence,
            event_type=event_type,
            payload=redact(payload or {}),
        )
        self._sequence += 1
        self._sink.emit(event)
        return event
