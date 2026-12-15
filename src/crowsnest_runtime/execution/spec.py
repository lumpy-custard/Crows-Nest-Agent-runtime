"""Worker specification and backend interface (ADR-17, ADR-36).

A :class:`WorkerSpec` describes *only* the things that may vary between
workers. Hardening (non-root, read-only root, no capabilities, no new
privileges, no host sockets) is not represented here at all, so it cannot be
switched off by configuration; backends apply it unconditionally.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..core.ports import EnvironmentUnavailable, ToolOutcomeUnknown

_IMAGE = re.compile(r"^[a-z0-9]+([._/:@-][a-z0-9]+)*$", re.IGNORECASE)
# Container paths that must never be mounted over or exposed.
_RESERVED_TARGETS = (
    "/",
    "/proc",
    "/sys",
    "/dev",
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/var/run",
)
# Host paths that must never be mounted into a worker.
_FORBIDDEN_SOURCES = (
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/run/podman",
    "/var/run/podman",
    "/run/containerd",
    "/proc",
    "/sys",
    "/dev",
    "/etc",
    "/root",
)


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Mount(_Spec):
    """A host directory bound into the worker. Host paths are absolute and resolved."""

    source: Path
    target: str
    read_only: bool = True

    @field_validator("source")
    @classmethod
    def _safe_source(cls, v: Path) -> Path:
        if not v.is_absolute():
            raise ValueError("mount source must be absolute")
        if any(c in str(v) for c in ":,\n"):
            raise ValueError("mount source contains illegal characters")
        resolved = Path(str(v)).resolve()
        for bad in _FORBIDDEN_SOURCES:
            if resolved == Path(bad) or Path(bad) in resolved.parents:
                raise ValueError(f"mount source {resolved} is forbidden")
        if "docker.sock" in resolved.name or resolved.is_socket():
            raise ValueError("sockets may not be mounted into workers")
        return resolved

    @field_validator("target")
    @classmethod
    def _safe_target(cls, v: str) -> str:
        p = PurePosixPath(v)
        if not p.is_absolute() or ".." in p.parts:
            raise ValueError("mount target must be an absolute path without '..'")
        norm = str(p)
        for reserved in _RESERVED_TARGETS:
            if norm == reserved or (reserved != "/" and norm.startswith(reserved + "/")):
                raise ValueError(f"mount target {norm} is reserved")
        if any(c in norm for c in ":,=\n"):
            raise ValueError("mount target contains illegal characters")
        return norm


class ResourceLimits(_Spec):
    cpus: float = Field(default=1.0, gt=0, le=64)
    memory_mb: int = Field(default=1024, ge=64, le=262_144)
    pids: int = Field(default=256, ge=16, le=32_768)
    tmpfs_mb: int = Field(default=64, ge=1, le=4_096)


class WorkerSpec(_Spec):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,62}$")
    image: str
    mounts: tuple[Mount, ...] = ()
    workdir: str = "/workspace"
    user: str = Field(default="65532:65532", pattern=r"^[0-9]+:[0-9]+$")
    # Set only after the daemon was verified rootless (ADR-47): container root is
    # then the runtime's unprivileged host user. Otherwise root is never allowed.
    rootless: bool = False
    network: Literal["none"] = "none"
    limits: ResourceLimits = ResourceLimits()
    labels: dict[str, str] = Field(default_factory=dict)
    # Non-secret environment only; credentials never enter workers (ADR-31).
    env: dict[str, str] = Field(default_factory=dict)

    @field_validator("image")
    @classmethod
    def _image(cls, v: str) -> str:
        if not _IMAGE.match(v) or v.startswith("-"):
            raise ValueError("invalid image reference")
        return v

    @field_validator("env")
    @classmethod
    def _no_secret_env(cls, v: dict[str, str]) -> dict[str, str]:
        for key in v:
            if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key):
                raise ValueError(f"invalid environment variable name {key!r}")
            if re.search(r"(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|CREDENTIAL|PRIVATE_KEY)", key):
                raise ValueError(f"environment variable {key} looks like a credential")
        return v

    @model_validator(mode="after")
    def _never_host_root(self) -> WorkerSpec:
        uid, gid = (int(x) for x in self.user.split(":"))
        if self.rootless:
            if (uid, gid) != (0, 0):
                raise ValueError("workers on a rootless daemon run as 0:0")
        elif uid == 0 or gid == 0:
            raise ValueError("workers never run as root on a rootful daemon")
        return self

    @model_validator(mode="after")
    def _distinct_targets(self) -> WorkerSpec:
        targets = [m.target for m in self.mounts]
        if len(targets) != len(set(targets)):
            raise ValueError("mount targets must be unique")
        return self


class ExecResult(_Spec):
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    truncated: bool = False


class WorkerHandle(_Spec):
    worker_id: str
    name: str


class BackendError(Exception):
    pass


class DaemonUnavailable(BackendError, EnvironmentUnavailable):
    """The worker daemon cannot be reached or does not identify itself. Transient:
    work resumes when the same daemon is back (ADR-47, ADR-48)."""


class DaemonMismatch(BackendError, EnvironmentUnavailable):
    """The worker daemon is not the one declared or verified: wrong mode, or a
    different engine id. Nothing runs until an operator has checked the daemon and
    restarted the runtime (ADR-47)."""


class WorkerLost(BackendError, EnvironmentUnavailable):
    """The task's worker is no longer running, confirmed by the runtime before a
    command was sent: the command certainly did not run (ADR-48)."""


class WorkerInterrupted(BackendError, ToolOutcomeUnknown):
    """The worker or its daemon went away while a command was running: whether the
    command took effect is unknown. Never retried automatically (ADR-14, ADR-48)."""


@dataclass(frozen=True)
class DaemonIdentity:
    """What the worker daemon says it is (ADR-47): its engine id and whether it
    runs rootless. The id persists across daemon restarts, so a different id at
    the same socket means a different daemon."""

    daemon_id: str
    rootless: bool


@runtime_checkable
class ExecutionBackend(Protocol):
    def start(self, spec: WorkerSpec) -> WorkerHandle: ...

    def exec(
        self,
        handle: WorkerHandle,
        argv: list[str],
        *,
        timeout_s: float,
        max_output: int,
        stdin: str | None = None,
    ) -> ExecResult: ...

    def destroy(self, handle: WorkerHandle) -> None: ...
