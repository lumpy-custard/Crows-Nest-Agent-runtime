"""In-memory execution backend for tests and standalone development."""

from __future__ import annotations

from collections.abc import Callable

from .spec import BackendError, ExecResult, WorkerHandle, WorkerSpec

Handler = Callable[[list[str]], ExecResult]


class FakeBackend:
    """Records lifecycle calls; commands are answered by ``handler``."""

    def __init__(self, handler: Handler | None = None, *, fail_start: bool = False) -> None:
        self._handler = handler or (lambda argv: ExecResult(exit_code=0, stdout="ok"))
        self._fail_start = fail_start
        self.started: list[WorkerSpec] = []
        self.commands: list[list[str]] = []
        self.stdins: list[str | None] = []
        self.destroyed: list[str] = []
        self.labels: dict[str, dict[str, str]] = {}
        self._live: set[str] = set()

    def start(self, spec: WorkerSpec) -> WorkerHandle:
        if self._fail_start:
            raise BackendError("simulated start failure")
        self.started.append(spec)
        worker_id = f"fake-{len(self.started)}"
        self._live.add(worker_id)
        self.labels[worker_id] = dict(spec.labels)
        return WorkerHandle(worker_id=worker_id, name=spec.name)

    def reap(self, task_id: str) -> list[str]:
        stale = [
            w
            for w in sorted(self._live)
            if self.labels.get(w, {}).get("io.crowsnest.runtime.task_id") == task_id
        ]
        for w in stale:
            self.destroy(WorkerHandle(worker_id=w, name=w))
        return stale

    def exec(
        self,
        handle: WorkerHandle,
        argv: list[str],
        *,
        timeout_s: float,
        max_output: int,
        stdin: str | None = None,
    ) -> ExecResult:
        if handle.worker_id not in self._live:
            raise BackendError("worker is not running")
        self.commands.append(list(argv))
        self.stdins.append(stdin)
        return self._handler(list(argv))

    def destroy(self, handle: WorkerHandle) -> None:
        self._live.discard(handle.worker_id)
        self.destroyed.append(handle.worker_id)

    @property
    def live(self) -> set[str]:
        return set(self._live)
