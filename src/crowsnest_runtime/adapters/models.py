"""Model routing and a scripted fake model (FR04, ADR-06)."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping

from ..core.ports import ModelAdapter, ModelRef, ModelRequest, ModelResponse


class ModelUnavailable(Exception):
    pass


class FixedModelRouter:
    """Routes a request to the adapter for the definition's single approved model.

    Initially there is no model-switching authority: the only model a task can
    use is the one pinned in its agent definition. Any mismatch is refused.
    """

    def __init__(self, adapters: Mapping[ModelRef, ModelAdapter]) -> None:
        self._adapters = dict(adapters)

    def complete(self, approved: ModelRef, request: ModelRequest) -> ModelResponse:
        if request.model != approved:
            raise ModelUnavailable(
                f"model {request.model} is not the approved model {approved} for this agent"
            )
        adapter = self._adapters.get(approved)
        if adapter is None:
            raise ModelUnavailable(f"no adapter configured for model {approved}")
        return adapter.complete(request)


ScriptStep = ModelResponse | Callable[[ModelRequest], ModelResponse]


class ScriptedModel:
    """Deterministic fake model for tests and evaluations.

    Replays a fixed sequence of responses; a step may be a callable that
    inspects the request (for example, to react to a tool result). Every
    request is recorded for assertions.
    """

    def __init__(self, script: Iterable[ScriptStep]) -> None:
        self._script = list(script)
        self._lock = threading.Lock()
        self.requests: list[ModelRequest] = []

    def complete(self, request: ModelRequest) -> ModelResponse:
        with self._lock:
            self.requests.append(request)
            if not self._script:
                raise RuntimeError("scripted model has no more responses")
            step = self._script.pop(0)
        return step(request) if callable(step) else step
