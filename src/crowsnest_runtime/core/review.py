"""Independent review port (FR13, ADR-08, ADR-39).

The loop asks a :class:`Validator` to review a candidate result after the
deterministic checks pass. The validator is a separate agent instance with no
side effects; its implementation lives outside the core
(``crowsnest_runtime.validation.reviewer``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from .contracts import TaskContract


@dataclass(frozen=True)
class ReviewRequest:
    contract: TaskContract
    deliverables: dict[str, Any]
    findings: tuple[str, ...]
    correction_cycle: int
    # Text of file deliverables as the runtime read them (ADR-43), and the checks
    # the candidate already passed. Both are evidence, not instructions.
    files: dict[str, str] = field(default_factory=dict)
    checks_passed: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewVerdict:
    passed: bool
    deficiencies: tuple[str, ...] = field(default_factory=tuple)
    reviewer: str = ""
    review_task_id: UUID | None = None

    def __post_init__(self) -> None:
        # A pass that lists deficiencies is contradictory: treat it as a failure upstream.
        if self.passed and self.deficiencies:
            raise ValueError("a passing verdict cannot list deficiencies")
        if not self.passed and not self.deficiencies:
            raise ValueError("a failing verdict must list at least one deficiency")


class ReviewUnavailable(Exception):
    """No trustworthy verdict could be obtained. The result must not be accepted."""


@runtime_checkable
class Validator(Protocol):
    def review(self, request: ReviewRequest) -> ReviewVerdict: ...
