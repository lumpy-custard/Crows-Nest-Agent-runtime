"""Docker execution backend (ADR-36).

Talks to the Docker daemon through the ``docker`` CLI, so the runtime has no
Docker SDK dependency. Every argument is passed as a list (never through a
shell). Hardening flags are applied unconditionally.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Sequence

from .spec import (
    BackendError,
    DaemonIdentity,
    DaemonUnavailable,
    ExecResult,
    ExecutionBackend,
    WorkerHandle,
    WorkerInterrupted,
    WorkerLost,
    WorkerSpec,
)

Runner = Callable[..., subprocess.CompletedProcess]

HARDENING_FLAGS: tuple[str, ...] = (
    "--read-only",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges:true",
    "--ipc=none",
    "--init",
)

MANAGED_LABEL = "io.crowsnest.runtime.managed"
TASK_LABEL = "io.crowsnest.runtime.task_id"

# What the docker CLI itself prints when it cannot reach the daemon. Matched only
# on the output of the runtime's own management commands (info, inspect, ps, run,
# rm), never on a worker command's output, which the agent controls.
_UNREACHABLE = (
    "cannot connect to the docker daemon",
    "failed to connect to the docker api",
    "error during connect",
    "is the docker daemon running",
    "connect: no such file or directory",
    "connect: connection refused",
    "connect: permission denied",
)


def daemon_unreachable(stderr: str) -> bool:
    text = stderr.lower()
    return any(marker in text for marker in _UNREACHABLE)


def build_run_args(spec: WorkerSpec, docker: str = "docker") -> list[str]:
    """Return the full ``docker run`` argv for ``spec``. Pure, so it can be tested."""
    lim = spec.limits
    args = [
        docker,
        "run",
        "--detach",
        "--name",
        spec.name,
        *HARDENING_FLAGS,
        f"--network={spec.network}",
        f"--user={spec.user}",
        f"--cpus={lim.cpus:g}",
        f"--memory={lim.memory_mb}m",
        f"--memory-swap={lim.memory_mb}m",
        f"--pids-limit={lim.pids}",
        f"--tmpfs=/tmp:rw,noexec,nosuid,nodev,size={lim.tmpfs_mb}m",
        f"--workdir={spec.workdir}",
        f"--label={MANAGED_LABEL}=true",
    ]
    for key, value in sorted(spec.labels.items()):
        args.append(f"--label={key}={value}")
    for key, value in sorted(spec.env.items()):
        args += ["--env", f"{key}={value}"]
    for m in spec.mounts:
        # ``z`` relabels for SELinux hosts (ignored elsewhere). Only directories
        # the runtime created under its workspace root are ever mounted.
        mode = "ro" if m.read_only else "rw"
        args += ["--volume", f"{m.source}:{m.target}:{mode},z"]
    # The worker idles; commands arrive through ``docker exec``.
    args += ["--entrypoint", "sleep", spec.image, "infinity"]
    return args


class DockerBackend(ExecutionBackend):
    def __init__(self, *, docker: str = "docker", runner: Runner = subprocess.run) -> None:
        self._docker = docker
        self._run = runner

    def _call(self, argv: Sequence[str], *, timeout: float = 60) -> subprocess.CompletedProcess:
        """Run a management command. A daemon that cannot be reached raises
        :class:`DaemonUnavailable` (transient), never a plain failure."""
        proc = self._call_raw(argv, timeout=timeout)
        if proc.returncode != 0 and daemon_unreachable(proc.stderr or ""):
            detail = (proc.stderr or "").strip()[:500]
            raise DaemonUnavailable(f"cannot reach the worker Docker daemon: {detail}")
        return proc

    def _call_raw(self, argv: Sequence[str], *, timeout: float = 60) -> subprocess.CompletedProcess:
        try:
            return self._run(
                list(argv), capture_output=True, text=True, timeout=timeout, check=False
            )
        except subprocess.TimeoutExpired:
            raise DaemonUnavailable(
                f"cannot reach the worker Docker daemon: {argv[1]} timed out"
            ) from None
        except OSError as exc:
            raise BackendError(f"{argv[1]} failed: {exc}") from None

    def start(self, spec: WorkerSpec) -> WorkerHandle:
        proc = self._call(build_run_args(spec, self._docker), timeout=120)
        if proc.returncode != 0:
            raise BackendError(f"docker run failed: {proc.stderr.strip()[:500]}")
        return WorkerHandle(worker_id=proc.stdout.strip(), name=spec.name)

    def worker_state(self, handle: WorkerHandle) -> str:
        """``"true <started-at>"`` while the worker runs; ``""`` if it is gone.
        Raises :class:`DaemonUnavailable` if the daemon cannot be asked."""
        proc = self._call(
            [
                self._docker,
                "inspect",
                "--type=container",
                "--format",
                "{{.State.Running}} {{.State.StartedAt}}",
                handle.worker_id,
            ],
            timeout=30,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""

    def exec(
        self,
        handle: WorkerHandle,
        argv: list[str],
        *,
        timeout_s: float,
        max_output: int,
        stdin: str | None = None,
    ) -> ExecResult:
        """Run a command in the worker (ADR-36), classifying infrastructure failures
        by the runtime's own checks, never by the command's output (ADR-48):

        * before sending it, the worker must be running: otherwise the command
          certainly did not run (:class:`DaemonUnavailable`, :class:`WorkerLost`);
        * if it fails and the worker is then gone, restarted or unreachable, its
          outcome is unknown (:class:`WorkerInterrupted`).
        """
        before = self.worker_state(handle)
        if not before.startswith("true "):
            raise WorkerLost(f"worker {handle.name} is not running; the command was not sent")
        # ``timeout`` inside the container stops the command; the outer timeout
        # is a backstop in case the daemon hangs.
        inner = ["timeout", "--signal=KILL", f"{max(1, int(timeout_s))}", *argv]
        try:
            interactive = ["--interactive"] if stdin is not None else []
            proc = self._run(
                [self._docker, "exec", *interactive, handle.worker_id, *inner],
                capture_output=True,
                text=True,
                input=stdin,
                timeout=timeout_s + 15,
                check=False,
            )
            out, err, code = proc.stdout or "", proc.stderr or "", proc.returncode
        except subprocess.TimeoutExpired:
            out, err, code = "", "command timed out", 124
        except OSError as exc:
            raise BackendError(f"docker exec failed: {exc}") from None
        if code != 0:
            try:
                after = self.worker_state(handle)
            except BackendError:
                after = ""
            if after != before:
                raise WorkerInterrupted(
                    f"worker {handle.name} or its daemon stopped while the command ran; "
                    "whether it took effect is unknown"
                )
        truncated = len(out) > max_output or len(err) > max_output
        return ExecResult(
            exit_code=code,
            stdout=out[:max_output],
            stderr=err[:max_output],
            timed_out=code in (124, 137),
            truncated=truncated,
        )

    def reap(self, task_id: str) -> list[str]:
        """Remove workers left by earlier attempts of ``task_id`` (e.g. after a crash)."""
        proc = self._call(
            [
                self._docker,
                "ps",
                "--all",
                "--quiet",
                f"--filter=label={MANAGED_LABEL}=true",
                f"--filter=label={TASK_LABEL}={task_id}",
            ]
        )
        if proc.returncode != 0:
            raise BackendError(f"docker ps failed: {proc.stderr.strip()[:500]}")
        ids = proc.stdout.split()
        for worker_id in ids:
            self.destroy(WorkerHandle(worker_id=worker_id, name=worker_id))
        return ids

    def daemon_identity(self) -> DaemonIdentity:
        """The daemon's engine id and whether it runs rootless (ADR-47).

        Asked afresh on every call: the runtime checks it before each worker it
        starts. Anything but a clear answer is an error, never a rootful daemon.
        """
        proc = self._call(
            [
                self._docker,
                "info",
                "--format",
                '{"id":{{json .ID}},"security_options":{{json .SecurityOptions}}}',
            ]
        )
        try:
            info = json.loads(proc.stdout) if proc.returncode == 0 else None
        except ValueError:
            info = None
        options = info.get("security_options") if isinstance(info, dict) else None
        daemon_id = info.get("id") if isinstance(info, dict) else None
        # An unreachable daemon prints null fields (and the CLI may still exit 0).
        if not isinstance(options, list) or not options:
            detail = (proc.stderr or proc.stdout).strip()[:500]
            raise DaemonUnavailable(f"cannot reach the worker Docker daemon: {detail}")
        if not isinstance(daemon_id, str) or not daemon_id.strip():
            raise DaemonUnavailable("the worker Docker daemon did not identify itself")
        return DaemonIdentity(
            daemon_id=daemon_id.strip(),
            rootless=any("name=rootless" in str(o) for o in options),
        )

    def is_rootless(self) -> bool:
        """Whether the daemon runs rootless: container root is then the runtime's
        own unprivileged host user, not root on the host."""
        return self.daemon_identity().rootless

    def destroy(self, handle: WorkerHandle) -> None:
        proc = self._call([self._docker, "rm", "--force", "--volumes", handle.worker_id])
        if proc.returncode != 0 and "No such container" not in proc.stderr:
            raise BackendError(f"docker rm failed: {proc.stderr.strip()[:500]}")
