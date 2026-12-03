"""Deterministic result checks (FR13, ADR-08).

These run before any model-based review and cannot be overridden by the
model's own claims about its output.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core import schema
from ..core.contracts import TaskContract


@dataclass(frozen=True)
class ValidationReport:
    passed: bool
    deficiencies: tuple[str, ...] = field(default_factory=tuple)


def _is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, dict | list | tuple | set):
        return len(value) == 0
    return False


def check_deliverables(contract: TaskContract, deliverables: dict[str, Any]) -> ValidationReport:
    """Every required deliverable is present and non-empty; nothing undeclared is returned."""
    deficiencies: list[str] = []
    declared = {d.name: d for d in contract.deliverables}
    for name, spec in declared.items():
        if spec.required and _is_empty(deliverables.get(name)):
            deficiencies.append(f"required deliverable '{name}' is missing or empty")
    for name in sorted(set(deliverables) - set(declared)):
        deficiencies.append(f"deliverable '{name}' was not requested by the task contract")
    for name, spec in declared.items():
        # File deliverables are paths here; their *content* is checked once the
        # runtime has read the file (validation.pipeline, ADR-43).
        if spec.is_file or spec.output_schema is None or _is_empty(deliverables.get(name)):
            continue
        for problem in schema.validate(deliverables[name], spec.output_schema, name):
            deficiencies.append(f"deliverable {problem}")
    return ValidationReport(passed=not deficiencies, deficiencies=tuple(deficiencies))
