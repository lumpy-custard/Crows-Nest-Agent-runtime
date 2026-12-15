"""Execution readiness: is the worker daemon there, and is it the right one? (ADR-48)

One probe, shared by readiness (``/ready``), the workers (which claim no task while
execution is unavailable) and the intake (which refuses new tasks meanwhile). The
probe is the same check that runs before every worker (ADR-47): the daemon must be
reachable, of the declared mode, and the daemon this runtime is bound to.

States:

* ``ready``: verified; workers may start.
* ``unavailable``: the daemon cannot be reached or does not identify itself.
  Transient: when the same daemon is back, the next probe makes the runtime
  ready again, with no operator action.
* ``mismatch``: wrong mode, or a different engine id than the one this runtime is
  bound to. Stays unready until an operator has checked the daemon and restarted
  the runtime (ADR-47).
* ``unchecked``: no probe has completed yet (start-up).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from .spec import DaemonMismatch, DaemonUnavailable

log = logging.getLogger(__name__)

State = Literal["ready", "unavailable", "mismatch", "unchecked"]


@dataclass(frozen=True)
class ExecutionStatus:
    state: State
    detail: str = ""
    daemon_id: str | None = None
    daemon_mode: str | None = None
    checked_at: str | None = None
    since: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def available(self) -> bool:
        return self.state == "ready"

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "detail": self.detail,
            "daemon_id": self.daemon_id,
            "daemon_mode": self.daemon_mode,
            "checked_at": self.checked_at,
            "since": self.since,
        }


class ExecutionHealth:
    """Probes the execution environment periodically and keeps the latest verdict.

    ``environment`` is a provider with ``verify_daemon()`` (and optionally
    ``daemon_mode`` and ``bound_daemon_id``). A probe older than ``max_age_s`` is
    never trusted: :meth:`status` then reports ``unavailable`` (fail closed) rather
    than an old ``ready``.
    """

    def __init__(
        self,
        environment: Any,
        *,
        interval_s: float = 5.0,
        max_age_s: float = 30.0,
        monotonic: Callable[[], float] = time.monotonic,
        on_change: Callable[[ExecutionStatus], None] | None = None,
    ) -> None:
        if interval_s <= 0 or max_age_s < interval_s:
            raise ValueError("need 0 < interval_s <= max_age_s")
        self._env = environment
        self._interval = interval_s
        self._max_age = max_age_s
        self._monotonic = monotonic
        self._on_change = on_change
        self._lock = threading.Lock()
        self._status = ExecutionStatus(state="unchecked", detail="not probed yet")
        self._probed_at: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.transitions = 0

    # ------------------------------------------------------------------ probing

    def probe(self) -> ExecutionStatus:
        """Check the daemon now and record the verdict."""
        mode = getattr(self._env, "daemon_mode", None)
        try:
            self._env.verify_daemon()
            state: State = "ready"
            detail = "worker daemon verified"
        except DaemonMismatch as exc:
            state, detail = "mismatch", str(exc)
        except DaemonUnavailable as exc:
            state, detail = "unavailable", str(exc)
        except Exception as exc:  # noqa: BLE001 - any doubt is unavailability
            state, detail = "unavailable", f"{type(exc).__name__}: {exc}"
        now = datetime.now(UTC).isoformat()
        with self._lock:
            previous = self._status
            since = previous.since if previous.state == state else now
            status = ExecutionStatus(
                state=state,
                detail=detail[:500],
                daemon_id=getattr(self._env, "bound_daemon_id", None),
                daemon_mode=mode,
                checked_at=now,
                since=since,
            )
            self._status = status
            self._probed_at = self._monotonic()
            changed = previous.state != state
            if changed:
                self.transitions += 1
        if changed:
            if state == "ready":
                log.info("execution ready: %s", detail[:200])
            else:
                log.warning("execution %s -> %s: %s", previous.state, state, detail[:200])
            if self._on_change is not None:
                self._on_change(status)
        return status

    def status(self) -> ExecutionStatus:
        """The latest verdict, or ``unavailable`` if it is too old to trust."""
        with self._lock:
            status, at = self._status, self._probed_at
        if at is not None and self._monotonic() - at > self._max_age:
            return ExecutionStatus(
                state="unavailable",
                detail=f"no execution probe for over {self._max_age:g}s",
                daemon_id=status.daemon_id,
                daemon_mode=status.daemon_mode,
                checked_at=status.checked_at,
                since=status.since,
            )
        return status

    def available(self) -> bool:
        return self.status().available

    # --------------------------------------------------------------- background

    def start(self) -> None:
        if self._thread is not None:
            return
        self.probe()
        self._thread = threading.Thread(target=self._run, name="execution-health", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval + 5)

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self.probe()
            except Exception:  # noqa: BLE001 - the probe must keep running
                log.exception("execution probe failed")
