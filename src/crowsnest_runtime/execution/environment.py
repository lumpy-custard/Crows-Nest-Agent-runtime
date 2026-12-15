"""Provisions an isolated worker and workspaces per task attempt (ADR-16, ADR-17)."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from typing import Any

from ..core.contracts import InputEvidence
from ..core.ports import (
    CapturedFile,
    CheckRun,
    CheckRunResult,
    CheckUnavailable,
    EnvironmentRequest,
    EnvironmentUnavailable,
    InputLimits,
    InputUnavailable,
    ToolProvider,
)
from .evidence import normalise_output_path, read_output_file, store_copy
from .files import WorkspaceFiles
from .inputs import InputStore
from .spec import (
    BackendError,
    DaemonMismatch,
    ExecutionBackend,
    Mount,
    ResourceLimits,
    WorkerHandle,
    WorkerInterrupted,
    WorkerSpec,
)
from .terminal import TerminalTool
from .workspace import TaskWorkspace, WorkspaceManager

#: Worker user on a rootless daemon. The daemon maps container root to the
#: runtime's own unprivileged host user, so workers can write the workspaces the
#: runtime created; they keep every other hardening flag (ADR-47).
ROOTLESS_WORKER_USER = "0:0"


def host_user() -> str:
    """Run workers as the invoking non-root user so bind mounts are writable."""
    uid, gid = os.getuid(), os.getgid()
    if uid == 0 or gid == 0:
        raise RuntimeError("refusing to run workers as root; configure a worker user explicitly")
    return f"{uid}:{gid}"


class ContainerEnvironment:
    def __init__(
        self,
        backend: ExecutionBackend,
        workspaces: WorkspaceManager,
        handle: WorkerHandle,
        workspace: TaskWorkspace,
        tools: list[ToolProvider],
        spec: WorkerSpec,
        input_evidence: InputEvidence | None = None,
        input_store: InputStore | None = None,
        verify_daemon: Callable[[], None] | None = None,
    ) -> None:
        self._backend = backend
        self._verify_daemon = verify_daemon or (lambda: None)
        self._workspaces = workspaces
        self._handle = handle
        self._workspace = workspace
        self._tools = tools
        self._spec = spec
        self._closed = False
        self._checks_run = 0
        # The task's input evidence (ADR-46), captured or re-verified at provisioning.
        self.input_evidence = input_evidence
        self._input_store = input_store
        self.retained_outputs: list[str] = []

    @property
    def tools(self) -> list[ToolProvider]:
        return self._tools

    @property
    def workspace(self) -> TaskWorkspace:
        return self._workspace

    def describe(self) -> dict[str, Any]:
        return {
            "worker": self._handle.name,
            "image": self._spec.image,
            "network": self._spec.network,
            "mounts": [{"target": m.target, "read_only": m.read_only} for m in self._spec.mounts],
            "outputs_dir": str(self._workspace.out),
        }

    # ----------------------------------------------------- validation (ADR-43)

    def _evidence_dir(self, cycle: int):
        return self._workspace.root / "evidence" / f"cycle-{cycle}"

    def capture(self, name: str, path: str, *, max_bytes: int, cycle: int) -> CapturedFile:
        relative = normalise_output_path(path)
        captured = read_output_file(self._workspace.out, relative, max_bytes)
        copy = store_copy(self._evidence_dir(cycle), name, captured)
        return CapturedFile(
            path=f"/out/{relative}",
            retained=str(copy.relative_to(self._workspaces.root)),
            check_path=f"/evidence/{name}/{relative.name}",
            sha256=captured.sha256,
            size=len(captured.content),
            content=captured.content,
        )

    def run_check(self, run: CheckRun) -> CheckRunResult:
        """Run a registered check in a fresh worker that sees only evidence and inputs."""
        inputs_dir = None
        if run.snapshot_inputs:
            evidence, store = self.input_evidence, self._input_store
            if evidence is None or store is None:
                raise CheckUnavailable(f"check {run.check_id}: the task's inputs were not captured")
            try:
                # Re-verified before every validation: a check judges only intact evidence.
                store.verify(str(evidence.task_id), evidence)
            except InputUnavailable as exc:
                raise CheckUnavailable(f"check {run.check_id}: {exc}") from None
            inputs_dir = store.files_dir(str(evidence.task_id))
        evidence = self._evidence_dir(run.cycle)
        evidence.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._checks_run += 1
        attempt = self._spec.labels.get("io.crowsnest.runtime.attempt_id", "x")
        try:
            mounts = [
                Mount(source=evidence, target="/evidence", read_only=True),
                Mount(source=run.code_dir, target="/check", read_only=True),
            ]
            if inputs_dir is not None:
                # Authoritative inputs: the snapshot taken before the agent ran, never
                # the live workspaces the agent (or anyone else) could have changed.
                mounts.append(Mount(source=inputs_dir, target="/inputs", read_only=True))
            else:
                mounts += [
                    Mount(source=s.path, target=f"/shared/{s.workspace_id}", read_only=True)
                    for s in self._workspace.shared
                ]
            spec = WorkerSpec(
                name=f"cn-chk-{attempt[:24]}-{run.cycle}-{self._checks_run}".lower(),
                image=run.image or self._spec.image,
                mounts=tuple(mounts),
                workdir="/tmp",
                user=self._spec.user,
                rootless=self._spec.rootless,
                limits=self._spec.limits,
                labels={**self._spec.labels, "io.crowsnest.runtime.role": "check"},
                env={"HOME": "/tmp"},
            )
        except ValueError as exc:
            raise CheckUnavailable(f"check {run.check_id} cannot be isolated: {exc}") from None
        try:
            # Checks are workers too: the daemon is verified again right before.
            self._verify_daemon()
            handle = self._backend.start(spec)
        except EnvironmentUnavailable:
            raise  # the infrastructure, not the check: the attempt is deferred (ADR-48)
        except BackendError as exc:
            raise CheckUnavailable(f"check {run.check_id} could not start: {exc}") from None
        try:
            res = self._backend.exec(
                handle,
                list(run.command),
                timeout_s=run.timeout_s,
                max_output=run.max_output,
                stdin=run.stdin,
            )
        except EnvironmentUnavailable:
            raise
        except WorkerInterrupted as exc:
            # A check only reads evidence: running it again is safe, so an interrupted
            # check defers the attempt instead of failing validation (ADR-48).
            raise EnvironmentUnavailable(f"check {run.check_id}: {exc}") from None
        except BackendError as exc:
            raise CheckUnavailable(f"check {run.check_id} failed to run: {exc}") from None
        finally:
            try:
                self._backend.destroy(handle)
            except BackendError:
                pass  # reaped with the task's workers later
        return CheckRunResult(
            exit_code=res.exit_code, stdout=res.stdout, stderr=res.stderr, timed_out=res.timed_out
        )

    def close(self) -> None:
        """Destroy the worker and scratch space; keep outputs. Safe to call twice."""
        if self._closed:
            return
        self._closed = True
        try:
            self._backend.destroy(self._handle)
        finally:
            self.retained_outputs = self._workspaces.release(self._workspace)


class ContainerEnvironmentProvider:
    def __init__(
        self,
        backend: ExecutionBackend,
        workspaces: WorkspaceManager,
        *,
        image: str,
        limits: ResourceLimits | None = None,
        user: str | None = None,
        command_timeout_s: int = 60,
        max_output: int = 20_000,
        input_limits: InputLimits | None = None,
        daemon: str = "rootful",
    ) -> None:
        if daemon not in ("rootful", "rootless"):
            raise ValueError(f"unknown daemon mode {daemon!r}")
        if daemon == "rootless" and user is not None:
            raise ValueError("a worker user cannot be configured with a rootless daemon")
        self._backend = backend
        self._daemon = daemon
        # The engine id of the first daemon verified as declared. Every later
        # worker must start on that same daemon (ADR-47).
        self._daemon_id: str | None = None
        self._daemon_lock = threading.Lock()
        self._workspaces = workspaces
        self._image = image
        self._limits = limits or ResourceLimits()
        self._user = user
        self._timeout = command_timeout_s
        self._max_output = max_output
        self._input_store = InputStore(workspaces, input_limits)

    def verify_daemon(self) -> None:
        """Check the daemon is the one the operator declared (ADR-47).

        Called immediately before every worker and check is started, never
        cached. Declared rootless but not: workers would run as real root on the
        host. Declared rootful but rootless: workers could not write their
        workspaces. A daemon that cannot be reached or that does not identify
        itself runs nothing. The first daemon verified binds this runtime: a
        different engine id later (a replaced daemon, or a socket now leading to
        another daemon) runs nothing until an operator restarts the runtime.

        A backend that cannot describe its daemon is trusted only when the
        declaration is rootful (the existing, conservative non-root worker user).
        """
        identify = getattr(self._backend, "daemon_identity", None)
        if identify is None:
            if self._daemon == "rootless":
                raise DaemonMismatch("cannot verify that the worker daemon is rootless")
            return
        identity = identify()
        if self._daemon == "rootless" and not identity.rootless:
            raise DaemonMismatch(
                "execution.daemon is rootless, but the Docker daemon is not: "
                "refusing to run workers as root on the host"
            )
        if self._daemon == "rootful" and identity.rootless:
            raise DaemonMismatch("the Docker daemon is rootless: set execution.daemon: rootless")
        with self._daemon_lock:
            if self._daemon_id is None:
                self._daemon_id = identity.daemon_id
            elif identity.daemon_id != self._daemon_id:
                raise DaemonMismatch(
                    f"the worker Docker daemon changed since it was verified "
                    f"({self._daemon_id} -> {identity.daemon_id}): refusing to start "
                    "workers; check the daemon, then restart the runtime"
                )

    @property
    def daemon_mode(self) -> str:
        return self._daemon

    @property
    def bound_daemon_id(self) -> str | None:
        """The engine id this runtime is bound to, once a daemon has been verified."""
        return self._daemon_id

    def _worker_user(self) -> str:
        if self._daemon == "rootless":
            return ROOTLESS_WORKER_USER
        return self._user or host_user()

    def provision(self, request: EnvironmentRequest) -> ContainerEnvironment:
        # Before touching the daemon at all (reaping included), and again right
        # before the worker is created.
        self.verify_daemon()
        # This attempt holds the task's lease, so any worker still labelled with
        # the task belongs to an attempt that died or lost its lease (ADR-38).
        reap = getattr(self._backend, "reap", None)
        if callable(reap):
            reap(request.task_id)
        ws = self._workspaces.create(request.task_id, request.attempt_id, request.shared_workspaces)
        evidence = None
        if request.inputs:
            # Before the agent's worker exists (ADR-46): capture the task's input
            # evidence, or re-verify the evidence an earlier attempt bound to the task.
            store = self._input_store
            try:
                if request.input_binding is not None:
                    evidence = store.verify(request.task_id, request.input_binding, request.inputs)
                else:
                    evidence = store.capture(request.task_id, request.inputs, ws.shared)
            except BaseException:
                self._workspaces.release(ws)
                raise
        mounts = [
            Mount(source=ws.work, target="/workspace", read_only=False),
            Mount(source=ws.out, target="/out", read_only=False),
        ]
        protected = {f.workspace for f in evidence.files} if evidence else set()
        files_dir = self._input_store.files_dir(request.task_id) if evidence else None
        for s in ws.shared:
            if s.workspace_id in protected:
                # The agent works on the same snapshot its checks judge, never on the
                # live source workspace.
                assert files_dir is not None
                mounts.append(
                    Mount(
                        source=files_dir / s.workspace_id,
                        target=f"/shared/{s.workspace_id}",
                        read_only=True,
                    )
                )
            else:
                mounts.append(
                    Mount(
                        source=s.path,
                        target=f"/shared/{s.workspace_id}",
                        read_only=s.mode != "write",
                    )
                )
        if files_dir is not None:
            mounts.append(Mount(source=files_dir, target="/inputs", read_only=True))
        spec = WorkerSpec(
            name=f"cn-{request.attempt_id[:32]}".lower(),
            image=self._image,
            mounts=tuple(mounts),
            user=self._worker_user(),
            rootless=self._daemon == "rootless",
            limits=self._limits,
            labels={
                "io.crowsnest.runtime.task_id": request.task_id,
                "io.crowsnest.runtime.attempt_id": request.attempt_id,
            },
            env={"HOME": "/tmp"},
        )
        try:
            self.verify_daemon()
            handle = self._backend.start(spec)
        except BaseException:
            self._workspaces.release(ws)
            raise
        terminal = TerminalTool(
            self._backend, handle, default_timeout_s=self._timeout, max_output=self._max_output
        )
        files = WorkspaceFiles(spec.mounts)
        return ContainerEnvironment(
            self._backend,
            self._workspaces,
            handle,
            ws,
            [terminal, files],
            spec,
            input_evidence=evidence,
            input_store=self._input_store,
            verify_daemon=self.verify_daemon,
        )
