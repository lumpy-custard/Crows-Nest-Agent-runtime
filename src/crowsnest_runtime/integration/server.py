"""The runtime as a Crows Nest service: intake, workers and publishing (ADR-41).

``crowsnest-runtime serve`` runs, in one process:

* the Backbone delivery endpoint (if ``integration.intake`` is configured);
* ``workers`` execution workers draining the durable queue;
* the Backbone publisher (if ``integration.backbone`` is configured).

Stopping (SIGINT/SIGTERM) stops intake and claiming at once; running attempts
finish their current task. A second signal exits immediately: leases then lapse
and the tasks resume elsewhere from their last checkpoint.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from ..service import ExecutionService

log = logging.getLogger(__name__)


class RuntimeServer:
    def __init__(
        self,
        services: list[ExecutionService],
        *,
        intake_server: Any = None,
        publisher: Any = None,
        poll_seconds: float = 1.0,
        publish_seconds: float = 2.0,
        metrics: Any = None,
    ) -> None:
        if not services:
            raise ValueError("at least one worker is required")
        self._services = services
        self._intake = intake_server
        self._publisher = publisher
        self._poll = poll_seconds
        self._publish_every = publish_seconds
        self.stopping = threading.Event()
        self._threads: list[threading.Thread] = []
        self.errors: list[str] = []
        from .metrics import ProcessMetrics

        self.metrics = metrics or ProcessMetrics()

    def start(self) -> None:
        for svc in self._services:
            self._spawn(f"worker-{svc.worker_id}", lambda s=svc: self._work(s))
        if self._publisher is not None:
            self._spawn("backbone-publisher", self._publish)
        if self._intake is not None:
            self._spawn("intake", self._intake.serve_forever)

    def stop(self) -> None:
        self.stopping.set()
        if self._intake is not None:
            self._intake.shutdown()
            self._intake.server_close()

    def join(self, timeout: float | None = None) -> None:
        for t in self._threads:
            t.join(timeout)
        if self._publisher is not None:
            self._safely(self._publisher.flush)  # last attempt to report outcomes

    def _spawn(self, name: str, target: Callable[[], None]) -> None:
        t = threading.Thread(target=target, name=name, daemon=True)
        t.start()
        self._threads.append(t)

    def _work(self, svc: ExecutionService) -> None:
        while not self.stopping.is_set():
            began = time.monotonic()
            ran = self._safely(svc.run_next)
            if ran is None:
                self.stopping.wait(self._poll)
            else:
                self.metrics.record_attempt(ran, time.monotonic() - began)

    def _publish(self) -> None:
        while not self.stopping.wait(self._publish_every):
            self._safely(self._publisher.flush)

    def _safely(self, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - keep the service alive, record why
            log.exception("%s failed", getattr(fn, "__name__", fn))
            self.errors.append(f"{type(exc).__name__}: {exc}")
            self.metrics.record_error()
            return None
