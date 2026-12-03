"""Dedicated terminal for a task, running inside its isolated worker (FR09, ADR-16)."""

from __future__ import annotations

from typing import Any

from ..core.contracts import SideEffectLevel
from ..core.ports import ToolResult, ToolSpec
from .spec import ExecutionBackend, WorkerHandle

TERMINAL_TOOL = "terminal.exec"


class TerminalTool:
    """A :class:`ToolProvider` offering one tool: run a shell command in the worker.

    The command runs with the worker's isolation (no network, read-only root,
    no capabilities); it can only change the task's own mounted workspaces.
    Output is external content and is returned as untrusted data.
    """

    def __init__(
        self,
        backend: ExecutionBackend,
        handle: WorkerHandle,
        *,
        default_timeout_s: int = 60,
        max_timeout_s: int = 600,
        max_output: int = 20_000,
    ) -> None:
        self._backend = backend
        self._handle = handle
        self._default_timeout = default_timeout_s
        self._max_timeout = max_timeout_s
        self._max_output = max_output
        self._results: dict[str, ToolResult] = {}

    def list_tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name=TERMINAL_TOOL,
                description=(
                    "Run a shell command in this task's isolated worker. Working directory "
                    "/workspace (scratch); write deliverable files to /out. No network access."
                ),
                side_effect=SideEffectLevel.MODIFY,
                idempotent=False,
                input_schema={
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "timeout_seconds": {"type": "integer"},
                    },
                    "required": ["command"],
                    "additionalProperties": False,
                },
            )
        ]

    def invoke(self, name: str, arguments: dict[str, Any], idempotency_key: str) -> ToolResult:
        if name != TERMINAL_TOOL:
            return ToolResult(ok=False, error=f"unknown tool '{name}'")
        if idempotency_key in self._results:
            return self._results[idempotency_key]
        command = arguments["command"]
        if not command.strip() or "\x00" in command:
            return ToolResult(ok=False, error="empty or invalid command")
        timeout = int(arguments.get("timeout_seconds", self._default_timeout))
        timeout = max(1, min(timeout, self._max_timeout))
        res = self._backend.exec(
            self._handle, ["sh", "-c", command], timeout_s=timeout, max_output=self._max_output
        )
        result = ToolResult(
            ok=res.exit_code == 0,
            output=res.model_dump(),
            error=None if res.exit_code == 0 else f"exit code {res.exit_code}",
        )
        self._results[idempotency_key] = result
        return result
