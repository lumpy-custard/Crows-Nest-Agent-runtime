"""Snapshots of authoritative validation inputs (ADR-46).

An agent must not be able to change the evidence its own work is validated
against. Before the agent's first step, the runtime reads each input that an
operator-registered check declares as authoritative, from the task's read-only
shared workspace, one path component at a time without following links, and
copies it to ``inputs/<task_id>/`` under the execution workspace root. That
directory is never mounted into an agent worker; checks see it read-only at
``/inputs``.

A manifest (``manifest.json``) binds the snapshots to the task: their sources,
sizes and SHA-256 hashes. It is written last, so a capture interrupted before the
agent ran leaves no manifest and is simply taken again. Once it exists, later
attempts of the task (retries, recovery after a crash) re-verify and reuse it;
they never capture again, so a source changed or replaced mid-task cannot
silently become the validation input.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path, PurePosixPath

from ..core.contracts import InputRecord
from ..core.ports import FileRejected, InputRequest, InputUnavailable
from .evidence import read_output_file
from .workspace import SharedMount, WorkspaceError, WorkspaceManager

MANIFEST = "manifest.json"
MANIFEST_VERSION = 1


def snapshot_name(ref: str) -> str:
    """A fixed, safe file name for one source reference."""
    return hashlib.sha256(ref.encode()).hexdigest()[:24]


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _sha256_of(path: Path) -> tuple[str, int]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    digest, size = hashlib.sha256(), 0
    with os.fdopen(fd, "rb") as fh:
        while chunk := fh.read(1 << 16):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


class InputStore:
    def __init__(self, workspaces: WorkspaceManager) -> None:
        self._workspaces = workspaces

    def directory(self, task_id: str) -> Path:
        return self._workspaces.inputs_dir(task_id)

    def snapshot(
        self, task_id: str, requests: list[InputRequest], shared: tuple[SharedMount, ...]
    ) -> list[InputRecord]:
        try:
            target = self.directory(task_id)
        except WorkspaceError as exc:
            raise InputUnavailable(str(exc)) from None
        wanted = {r.ref: r for r in requests}
        if (target / MANIFEST).is_file():
            return self._verify(target, wanted)
        # No manifest: nothing was captured, or a capture was interrupted before the
        # agent ran. Start clean.
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(mode=0o700)
        mounts = {m.workspace_id: m for m in shared}
        writable = [m for m in shared if m.mode == "write"]
        records: list[InputRecord] = []
        for ref, req in sorted(wanted.items()):
            mount = mounts.get(req.workspace)
            if mount is None:
                raise InputUnavailable(f"input {ref}: workspace {req.workspace!r} is not granted")
            if mount.mode != "read":
                raise InputUnavailable(f"input {ref}: its workspace must be granted read-only")
            for w in writable:
                if _overlaps(mount.path.resolve(), w.path.resolve()):
                    raise InputUnavailable(
                        f"input {ref}: its workspace is writable through {w.workspace_id!r}"
                    )
            try:
                captured = read_output_file(
                    mount.path,
                    PurePosixPath(req.path),
                    req.max_bytes,
                    shown_prefix=f"/shared/{req.workspace}",
                )
            except FileRejected as exc:
                raise InputUnavailable(f"input {ref}: {exc}") from None
            name = snapshot_name(ref)
            _write_private(target / name, captured.content)
            records.append(
                InputRecord(
                    ref=ref,
                    workspace=req.workspace,
                    path=req.path,
                    file=name,
                    sha256=captured.sha256,
                    bytes=len(captured.content),
                    retained=str((target / name).relative_to(self._workspaces.root)),
                )
            )
        manifest = {
            "version": MANIFEST_VERSION,
            "task_id": task_id,
            "inputs": [r.model_dump() for r in records],
        }
        tmp = target / f".{MANIFEST}.tmp"
        _write_private(tmp, json.dumps(manifest, sort_keys=True).encode())
        os.replace(tmp, target / MANIFEST)
        return records

    def _verify(self, target: Path, wanted: dict[str, InputRequest]) -> list[InputRecord]:
        try:
            manifest = json.loads((target / MANIFEST).read_bytes())
            records = [InputRecord.model_validate(r) for r in manifest["inputs"]]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise InputUnavailable(f"the input manifest cannot be read: {exc}") from None
        by_ref = {r.ref: r for r in records}
        if set(by_ref) != set(wanted):
            raise InputUnavailable(
                "this attempt names different inputs from those captured for the task: "
                f"captured {sorted(by_ref)}, named {sorted(wanted)}"
            )
        for rec in records:
            path = target / rec.file
            if path.is_symlink() or not path.is_file():
                raise InputUnavailable(f"input {rec.ref}: its snapshot is missing")
            sha, size = _sha256_of(path)
            if sha != rec.sha256 or size != rec.bytes:
                raise InputUnavailable(f"input {rec.ref}: its snapshot does not match its hash")
        return sorted(records, key=lambda r: r.ref)
