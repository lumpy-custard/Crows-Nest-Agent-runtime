"""Private and shared task workspaces on the host (ADR-16, FR09).

Layout under the configured root::

    tasks/<task_id>/<attempt_id>/work   scratch, read-write, deleted on close
    tasks/<task_id>/<attempt_id>/out    authorised outputs, read-write, retained
    shared/<workspace_id>               shared task workspaces, by explicit grant
    inputs/<task_id>                    input evidence: manifest.json and files/ (ADR-46);
                                        workers see files/ read-only, never the manifest

Workers only ever see directories created here. All paths are resolved and
checked to stay inside the root, so ids cannot escape it.
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class WorkspaceError(Exception):
    pass


@dataclass(frozen=True)
class SharedMount:
    workspace_id: str
    path: Path
    mode: Literal["read", "write"]


@dataclass(frozen=True)
class TaskWorkspace:
    root: Path
    work: Path
    out: Path
    shared: tuple[SharedMount, ...]


class WorkspaceManager:
    def __init__(self, root: str | Path) -> None:
        self._root = Path(root).resolve()
        (self._root / "tasks").mkdir(parents=True, exist_ok=True, mode=0o700)
        (self._root / "shared").mkdir(parents=True, exist_ok=True, mode=0o700)
        (self._root / "inputs").mkdir(parents=True, exist_ok=True, mode=0o700)

    @property
    def root(self) -> Path:
        return self._root

    def _inside(self, path: Path) -> Path:
        resolved = path.resolve()
        if resolved != self._root and self._root not in resolved.parents:
            raise WorkspaceError(f"{path} escapes the workspace root")
        return resolved

    @staticmethod
    def _check_id(kind: str, value: str) -> str:
        if not _ID.match(value):
            raise WorkspaceError(f"invalid {kind} {value!r}")
        return value

    def inputs_dir(self, task_id: str) -> Path:
        """Where a task's input snapshots live (ADR-46). Not created here, and never
        a symbolic link (which could redirect snapshots elsewhere)."""
        path = self._root / "inputs" / self._check_id("task id", task_id)
        if path.is_symlink():
            raise WorkspaceError(f"{path} is a symbolic link")
        self._inside(path.parent)
        return path

    def create(
        self,
        task_id: str,
        attempt_id: str,
        shared: tuple[tuple[str, Literal["read", "write"]], ...] = (),
    ) -> TaskWorkspace:
        base = self._inside(
            self._root
            / "tasks"
            / self._check_id("task id", task_id)
            / self._check_id("attempt id", attempt_id)
        )
        if base.exists():
            raise WorkspaceError(f"workspace for attempt {attempt_id} already exists")
        work, out = base / "work", base / "out"
        for d in (work, out):
            d.mkdir(parents=True, mode=0o700)
        mounts = []
        for workspace_id, mode in shared:
            # Resolving inside ``_inside`` also rejects a symlink pointing out of the root.
            path = self._inside(
                self._root / "shared" / self._check_id("workspace id", workspace_id)
            )
            if not path.is_dir():
                if mode != "write":
                    raise WorkspaceError(f"shared workspace {workspace_id!r} does not exist")
                path.mkdir(mode=0o700)
            mounts.append(SharedMount(workspace_id, path, mode))
        return TaskWorkspace(root=base, work=work, out=out, shared=tuple(mounts))

    def release(self, ws: TaskWorkspace) -> list[str]:
        """Delete scratch space; keep authorised outputs. Returns retained output files."""
        self._inside(ws.root)
        shutil.rmtree(ws.work, ignore_errors=True)
        kept: list[str] = []
        for dirpath, dirs, files in os.walk(ws.out, followlinks=False):
            for d in list(dirs):
                if (Path(dirpath) / d).is_symlink():
                    (Path(dirpath) / d).unlink()
                    dirs.remove(d)
            for f in files:
                full = Path(dirpath) / f
                if full.is_symlink():
                    # A worker could plant a link pointing outside its outputs.
                    full.unlink()
                    continue
                kept.append(str(full.relative_to(ws.out)))
        return sorted(kept)
