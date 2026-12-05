"""Input evidence: immutable snapshots of authoritative validation inputs (ADR-46).

An agent must not be able to change the evidence its own work is validated
against, and neither may anyone else once the task has started. Before the
agent's worker starts, the runtime reads each input an operator-registered check
declares as authoritative from the task's read-only shared workspace (one path
component at a time, without following links, a regular file only, within its
limits, and unchanged while it was read), and copies it into a task snapshot::

    inputs/<task_id>/manifest.json            the input evidence manifest
    inputs/<task_id>/files/<workspace>/<path> the copies, 0600 in 0700 directories

The snapshot is assembled in a staging directory and published by one rename,
so an interrupted capture leaves nothing that could be taken for evidence. The
manifest's SHA-256 is bound durably to the task (in its checkpoints) the moment
the capture completes. Every later attempt - correction cycles, pause and
resume, recovery after a crash or a lost lease - re-verifies the snapshot against
that binding and never captures again; a missing or altered snapshot fails
closed. Snapshots are re-verified before every validation as well.

Agent and check workers see ``files/`` read-only (at ``/inputs``; the agent also
at ``/shared/<workspace>`` in place of the live workspace). The manifest itself
is mounted into no worker.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from ..core.contracts import InputEvidence, InputRecord
from ..core.ports import FileRejected, InputLimits, InputRequest, InputUnavailable
from .evidence import Captured, read_output_file
from .workspace import SharedMount, WorkspaceError, WorkspaceManager

MANIFEST = "manifest.json"
FILES = "files"
MANIFEST_VERSION = 2
CAPTURE_TRIES = 3


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _stat_key(path: Path) -> tuple[int, ...] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _read_unchanged(mount: Path, relative: PurePosixPath, max_bytes: int, shown: str) -> Captured:
    """Read a source file, retrying if it changed (or was replaced) while being read."""
    for _ in range(CAPTURE_TRIES):
        before = _stat_key(mount / relative)
        captured = read_output_file(mount, relative, max_bytes, shown_prefix=shown)
        after = _stat_key(mount / relative)
        if before is not None and before == after and before[2] == len(captured.content):
            return captured
    raise FileRejected(f"{shown}/{relative} kept changing while it was being captured")


def _manifest_bytes(evidence: InputEvidence) -> bytes:
    doc = {
        "version": MANIFEST_VERSION,
        "snapshot_id": str(evidence.snapshot_id),
        "task_id": str(evidence.task_id),
        "captured_at": evidence.captured_at.isoformat(),
        "files": [f.model_dump(exclude={"retained"}) for f in evidence.files],
    }
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()


class InputStore:
    def __init__(self, workspaces: WorkspaceManager, limits: InputLimits | None = None) -> None:
        self._workspaces = workspaces
        self._limits = limits or InputLimits()

    def directory(self, task_id: str) -> Path:
        try:
            return self._workspaces.inputs_dir(task_id)
        except WorkspaceError as exc:
            raise InputUnavailable(str(exc)) from None

    def files_dir(self, task_id: str) -> Path:
        return self.directory(task_id) / FILES

    # ------------------------------------------------------------ capture

    def capture(
        self,
        task_id: str,
        requests: list[InputRequest] | tuple[InputRequest, ...],
        shared: tuple[SharedMount, ...],
        *,
        now: datetime | None = None,
    ) -> InputEvidence:
        """Take the task's snapshot. Only for a task with no input evidence bound to
        it yet: whatever an earlier, interrupted capture left is discarded."""
        target = self.directory(task_id)
        wanted = {r.ref: r for r in requests}
        if not wanted:
            raise InputUnavailable("no inputs to capture")
        if len(wanted) > self._limits.max_files:
            raise InputUnavailable(
                f"{len(wanted)} inputs exceed the limit of {self._limits.max_files} files"
            )
        mounts = {m.workspace_id: m for m in shared}
        for ref, req in sorted(wanted.items()):
            self._check_grant(ref, req, mounts.get(req.workspace), shared)
        parent = target.parent
        for leftover in parent.glob(f".staging-{task_id}-*"):
            shutil.rmtree(leftover, ignore_errors=True)
        if target.is_symlink():
            raise InputUnavailable(f"{target} is a symbolic link")
        if target.exists():
            shutil.rmtree(target)
        staging = parent / f".staging-{task_id}-{uuid.uuid4().hex}"
        staging.mkdir(mode=0o700)
        try:
            evidence = self._fill(staging, task_id, wanted, mounts, now or datetime.now(UTC))
            os.rename(staging, target)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return evidence

    def _check_grant(
        self,
        ref: str,
        req: InputRequest,
        mount: SharedMount | None,
        shared: tuple[SharedMount, ...],
    ) -> None:
        if mount is None:
            raise InputUnavailable(f"input {ref}: workspace {req.workspace!r} is not granted")
        if mount.mode != "read":
            raise InputUnavailable(f"input {ref}: its workspace must be granted read-only")
        source = mount.path.resolve()
        for other in shared:
            if other.workspace_id == mount.workspace_id:
                continue
            if _overlaps(source, other.path.resolve()):
                how = "writable" if other.mode == "write" else "also reachable"
                # The live source must not be reachable by any other name.
                raise InputUnavailable(
                    f"input {ref}: its workspace is {how} through {other.workspace_id!r}"
                )

    def _fill(
        self,
        staging: Path,
        task_id: str,
        wanted: dict[str, InputRequest],
        mounts: dict[str, SharedMount],
        now: datetime,
    ) -> InputEvidence:
        files = staging / FILES
        files.mkdir(mode=0o700)
        total = 0
        records: list[InputRecord] = []
        for ref, req in sorted(wanted.items()):
            limit = min(req.max_bytes, self._limits.max_file_bytes)
            try:
                captured = _read_unchanged(
                    mounts[req.workspace].path,
                    PurePosixPath(req.path),
                    limit,
                    f"/shared/{req.workspace}",
                )
            except FileRejected as exc:
                raise InputUnavailable(f"input {ref}: {exc}") from None
            total += len(captured.content)
            if total > self._limits.max_total_bytes:
                raise InputUnavailable(
                    f"the task's inputs exceed the limit of {self._limits.max_total_bytes} bytes"
                )
            relative = PurePosixPath(req.workspace, req.path)
            dest = files.joinpath(*relative.parts)
            directory = files
            for part in relative.parts[:-1]:
                directory = directory / part
                if not directory.exists():
                    directory.mkdir(mode=0o700)
            _write_private(dest, captured.content)
            records.append(
                InputRecord(
                    ref=ref,
                    workspace=req.workspace,
                    path=req.path,
                    file=str(relative),
                    sha256=captured.sha256,
                    bytes=len(captured.content),
                    retained=str(PurePosixPath("inputs", task_id, FILES, relative)),
                )
            )
        draft = InputEvidence(
            snapshot_id=uuid.uuid4(),
            task_id=task_id,
            manifest_sha256="0" * 64,
            captured_at=now,
            files=tuple(records),
        )
        manifest = _manifest_bytes(draft)
        _write_private(staging / MANIFEST, manifest)
        return draft.model_copy(update={"manifest_sha256": hashlib.sha256(manifest).hexdigest()})

    # ------------------------------------------------------------- verify

    def verify(
        self,
        task_id: str,
        binding: InputEvidence,
        requests: list[InputRequest] | tuple[InputRequest, ...] | None = None,
    ) -> InputEvidence:
        """Re-verify the snapshot bound to the task: the manifest's hash, and every
        file's hash and size. Never captures. ``InputUnavailable`` on any difference."""
        if str(binding.task_id) != task_id:
            raise InputUnavailable("the input evidence belongs to a different task")
        if requests is not None:
            named = {r.ref for r in requests}
            bound = {f.ref for f in binding.files}
            if named != bound:
                raise InputUnavailable(
                    "this attempt names different inputs from those captured for the task: "
                    f"captured {sorted(bound)}, named {sorted(named)}"
                )
        target = self.directory(task_id)
        try:
            manifest = read_output_file(
                target, PurePosixPath(MANIFEST), 10_000_000, shown_prefix="input evidence"
            )
        except (FileRejected, OSError) as exc:
            raise InputUnavailable(
                f"the task's input evidence manifest is unusable: {exc}"
            ) from None
        if manifest.sha256 != binding.manifest_sha256:
            raise InputUnavailable(
                "the task's input evidence manifest does not match the evidence bound to the task"
            )
        for rec in binding.files:
            try:
                copy = read_output_file(
                    target / FILES, PurePosixPath(rec.file), rec.bytes, shown_prefix="/inputs"
                )
            except (FileRejected, OSError) as exc:
                raise InputUnavailable(
                    f"input {rec.ref}: its snapshot is unusable: {exc}"
                ) from None
            if copy.sha256 != rec.sha256:
                raise InputUnavailable(f"input {rec.ref}: its snapshot does not match its hash")
        return binding
