"""Local in-process tool catalogue, used for fakes and standalone tools."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from ..core.ports import ToolOutcomeUnknown, ToolResult, ToolSpec

ToolFn = Callable[[dict[str, Any]], Any]


class LocalToolCatalogue:
    """Registers plain Python callables as tools.

    A callable returns its output or raises. Exceptions become ``ok=False``
    results unless they are :class:`ToolOutcomeUnknown`, which the runtime
    treats as an uncertain side effect.

    Calls with an idempotency key already seen return the recorded result
    instead of running again, mirroring what an idempotent service would do.
    """

    def __init__(self) -> None:
        self._tools: dict[str, tuple[ToolSpec, ToolFn]] = {}
        self._seen: dict[str, ToolResult] = {}
        self._lock = threading.Lock()
        self.invocations: list[tuple[str, dict[str, Any], str]] = []

    def register(self, spec: ToolSpec, fn: ToolFn) -> None:
        if spec.name in self._tools:
            raise ValueError(f"tool '{spec.name}' already registered")
        self._tools[spec.name] = (spec, fn)

    def list_tools(self) -> list[ToolSpec]:
        return [spec for spec, _ in self._tools.values()]

    def invoke(self, name: str, arguments: dict[str, Any], idempotency_key: str) -> ToolResult:
        with self._lock:
            if idempotency_key in self._seen:
                return self._seen[idempotency_key]
            self.invocations.append((name, dict(arguments), idempotency_key))
        spec_fn = self._tools.get(name)
        if spec_fn is None:
            return ToolResult(ok=False, error=f"unknown tool '{name}'")
        _, fn = spec_fn
        try:
            result = ToolResult(ok=True, output=fn(arguments))
        except ToolOutcomeUnknown:
            raise
        except Exception as exc:  # noqa: BLE001 - tool failures are reported, not raised
            result = ToolResult(ok=False, error=f"{type(exc).__name__}: {exc}")
        with self._lock:
            self._seen[idempotency_key] = result
        return result


__all__ = ["LocalToolCatalogue", "ToolOutcomeUnknown"]
