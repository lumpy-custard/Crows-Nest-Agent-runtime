"""Local in-process tool catalogue, used for fakes and standalone tools."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from ..core.ports import (
    CredentialBroker,
    CredentialDenied,
    Secret,
    ToolOutcomeUnknown,
    ToolResult,
    ToolSpec,
)
from .credentials import scrub

ToolFn = Callable[..., Any]


class LocalToolCatalogue:
    """Registers plain Python callables as tools.

    A callable takes ``(arguments)``, or ``(arguments, secret)`` when it was
    registered with a ``credential``. It returns its output or raises.
    Exceptions become ``ok=False`` results unless they are
    :class:`ToolOutcomeUnknown`, which the runtime treats as an uncertain side
    effect.

    Credentialed tools lease their secret from the broker per call; the secret
    is scrubbed from outputs and errors so it cannot reach the model or logs.

    Calls with an idempotency key already seen return the recorded result
    instead of running again, mirroring what an idempotent service would do.
    """

    def __init__(self, broker: CredentialBroker | None = None) -> None:
        self._broker = broker
        self._tools: dict[str, tuple[ToolSpec, ToolFn, str | None]] = {}
        self._seen: dict[str, ToolResult] = {}
        self._lock = threading.Lock()
        self.invocations: list[tuple[str, dict[str, Any], str]] = []

    def register(self, spec: ToolSpec, fn: ToolFn, *, credential: str | None = None) -> None:
        if spec.name in self._tools:
            raise ValueError(f"tool '{spec.name}' already registered")
        if credential is not None and self._broker is None:
            raise ValueError(f"tool '{spec.name}' needs a credential but no broker is configured")
        self._tools[spec.name] = (spec, fn, credential)

    def list_tools(self) -> list[ToolSpec]:
        return [spec for spec, _, _ in self._tools.values()]

    def invoke(self, name: str, arguments: dict[str, Any], idempotency_key: str) -> ToolResult:
        with self._lock:
            if idempotency_key in self._seen:
                return self._seen[idempotency_key]
        entry = self._tools.get(name)
        if entry is None:
            return ToolResult(ok=False, error=f"unknown tool '{name}'")
        _, fn, credential = entry
        secret: Secret | None = None
        if credential is not None:
            assert self._broker is not None
            task_id = idempotency_key.split(":", 1)[0]
            try:
                secret = self._broker.lease(credential, task_id=task_id, purpose=name)
            except CredentialDenied as exc:
                return ToolResult(ok=False, error=f"credential unavailable: {exc}")
        with self._lock:
            self.invocations.append((name, dict(arguments), idempotency_key))
        try:
            output = fn(arguments, secret) if secret is not None else fn(arguments)
            result = ToolResult(ok=True, output=output)
        except ToolOutcomeUnknown as exc:
            if secret is not None:
                raise ToolOutcomeUnknown(scrub(str(exc), secret.reveal())) from None
            raise
        except Exception as exc:  # noqa: BLE001 - tool failures are reported, not raised
            result = ToolResult(ok=False, error=f"{type(exc).__name__}: {exc}")
        if secret is not None:
            raw = secret.reveal()
            result = ToolResult(
                ok=result.ok,
                output=scrub(result.output, raw),
                error=scrub(result.error, raw) if result.error else None,
            )
        with self._lock:
            self._seen[idempotency_key] = result
        return result


__all__ = ["LocalToolCatalogue", "ToolOutcomeUnknown"]
