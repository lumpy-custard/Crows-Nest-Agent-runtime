"""Workspace file tools bound to one task's mounts (ADR-16).

These run on the host, outside the worker, but can only reach the directories
already mounted into that task's worker: ``/workspace``, ``/out`` and granted
``/shared/<id>`` paths. Paths are resolved and checked to stay inside the
mount, so ``..`` and symlinks cannot escape.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

from ..core.contracts import SideEffectLevel
from ..core.ports import ToolResult, ToolSpec
from .spec import Mount

LIST_TOOL = "workspace.list"
READ_TOOL = "workspace.read"
WRITE_TOOL = "output.write"


class WorkspaceFiles:
    def __init__(
        self,
        mounts: tuple[Mount, ...],
        *,
        max_read_bytes: int = 64_000,
        max_write_bytes: int = 1_000_000,
        max_entries: int = 500,
    ) -> None:
        self._mounts = {m.target: m for m in mounts}
        self._max_read = max_read_bytes
        self._max_write = max_write_bytes
        self._max_entries = max_entries

    def list_tools(self) -> list[ToolSpec]:
        path_schema = {"type": "string"}
        return [
            ToolSpec(
                name=LIST_TOOL,
                description=(
                    "List files under a workspace path such as /shared/<id>, /workspace or /out."
                ),
                side_effect=SideEffectLevel.READ,
                input_schema={
                    "type": "object",
                    "properties": {"path": path_schema},
                    "required": ["path"],
                    "additionalProperties": False,
                },
            ),
            ToolSpec(
                name=READ_TOOL,
                description=(
                    f"Read a text file from the task's workspaces (up to {self._max_read} bytes)."
                ),
                side_effect=SideEffectLevel.READ,
                input_schema={
                    "type": "object",
                    "properties": {"path": path_schema},
                    "required": ["path"],
                    "additionalProperties": False,
                },
            ),
            ToolSpec(
                name=WRITE_TOOL,
                description="Write a text file under /out, the task's retained output directory.",
                side_effect=SideEffectLevel.MODIFY,
                input_schema={
                    "type": "object",
                    "properties": {"path": path_schema, "content": {"type": "string"}},
                    "required": ["path", "content"],
                    "additionalProperties": False,
                },
            ),
        ]

    # ---------------------------------------------------------------- tools

    def invoke(self, name: str, arguments: dict[str, Any], idempotency_key: str) -> ToolResult:
        try:
            if name == LIST_TOOL:
                return self._list(arguments["path"])
            if name == READ_TOOL:
                return self._read(arguments["path"])
            if name == WRITE_TOOL:
                return self._write(arguments["path"], arguments["content"])
        except _PathError as exc:
            return ToolResult(ok=False, error=str(exc))
        return ToolResult(ok=False, error=f"unknown tool '{name}'")

    def _list(self, path: str) -> ToolResult:
        if PurePosixPath(path) == PurePosixPath("/"):
            return ToolResult(ok=True, output={"entries": sorted(self._mounts)})
        host, mount = self._resolve(path)
        if not host.is_dir():
            return ToolResult(ok=False, error=f"{path} is not a directory")
        entries = []
        for p in sorted(host.rglob("*")):
            if len(entries) >= self._max_entries:
                break
            if p.is_symlink() or not self._contained(p.resolve(), mount):
                continue
            rel = PurePosixPath(mount.target) / p.relative_to(mount.source).as_posix()
            entries.append(
                {
                    "path": str(rel),
                    "type": "dir" if p.is_dir() else "file",
                    "bytes": p.stat().st_size if p.is_file() else None,
                }
            )
        return ToolResult(ok=True, output={"entries": entries})

    def _read(self, path: str) -> ToolResult:
        host, _ = self._resolve(path)
        if not host.is_file():
            return ToolResult(ok=False, error=f"{path} is not a file")
        with host.open("rb") as fh:
            data = fh.read(self._max_read + 1)
        truncated = len(data) > self._max_read
        text = data[: self._max_read].decode("utf-8", errors="replace")
        return ToolResult(ok=True, output={"path": path, "content": text, "truncated": truncated})

    def _write(self, path: str, content: str) -> ToolResult:
        if not (
            PurePosixPath(path).is_relative_to("/out")
            and PurePosixPath(path) != PurePosixPath("/out")
        ):
            raise _PathError("output.write only writes files under /out")
        encoded = content.encode("utf-8")
        if len(encoded) > self._max_write:
            raise _PathError(f"content exceeds {self._max_write} bytes")
        host, mount = self._resolve(path, must_exist=False)
        if mount.read_only:
            raise _PathError(f"{path} is read-only")
        host.parent.mkdir(parents=True, exist_ok=True)
        if not self._contained(host.parent.resolve(), mount):
            raise _PathError(f"{path} escapes its workspace")
        if host.is_symlink():
            raise _PathError(f"{path} is a symlink")
        host.write_bytes(encoded)
        return ToolResult(ok=True, output={"path": path, "bytes": len(encoded)})

    # -------------------------------------------------------------- helpers

    def _resolve(self, path: str, *, must_exist: bool = True) -> tuple[Path, Mount]:
        p = PurePosixPath(path)
        if not p.is_absolute() or ".." in p.parts or "\x00" in path:
            raise _PathError("paths must be absolute workspace paths without '..'")
        mount = None
        for target, m in self._mounts.items():
            if p == PurePosixPath(target) or p.is_relative_to(target):
                if mount is None or len(target) > len(mount.target):
                    mount = m
        if mount is None:
            raise _PathError(f"{path} is not in this task's workspaces: {sorted(self._mounts)}")
        rel = p.relative_to(mount.target)
        host = mount.source / rel
        if must_exist and not host.exists():
            raise _PathError(f"{path} does not exist")
        if host.exists() and not self._contained(host.resolve(), mount):
            raise _PathError(f"{path} escapes its workspace")
        return host, mount

    @staticmethod
    def _contained(resolved: Path, mount: Mount) -> bool:
        root = mount.source.resolve()
        return resolved == root or root in resolved.parents


class _PathError(Exception):
    pass
