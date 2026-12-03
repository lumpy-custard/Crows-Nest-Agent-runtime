"""Agent definitions and registry (FR02, ADR-04, ADR-05, ADR-26, ADR-30).

A *definition* is a versioned configuration; an *instance* is one execution of
it. Definitions move through ``draft -> approved -> active`` and may only be
activated after both a passing evaluation and a human approval are recorded.
Active definitions are immutable: a change is a new version.
"""

from __future__ import annotations

import threading
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from ..core.contracts import SideEffect, SideEffectLevel
from ..core.ports import ModelRef


class AgentRole(StrEnum):
    DIRECTOR = "director"
    SPECIALIST = "specialist"
    VALIDATOR = "validator"


class DefinitionStatus(StrEnum):
    DRAFT = "draft"
    APPROVED = "approved"
    ACTIVE = "active"
    RETIRED = "retired"
    REJECTED = "rejected"


class AgentDefinition(BaseModel):
    """Versioned agent configuration. Behaviour differs by config, not by engine (ADR-01)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, pattern=r"^[a-z][a-z0-9_-]*$")
    version: int = Field(ge=1)
    role: AgentRole = AgentRole.SPECIALIST
    description: str = ""
    # Exactly one approved model per definition in the initial release (ADR-06).
    model: ModelRef
    system_prompt: str = ""
    # Speciality restriction on tools (ADR-11). ``None`` means unrestricted
    # discovery; it never grants execution, which the task scope controls.
    tool_restriction: frozenset[str] | None = None
    # Same model for skills (ADR-12). Loading a skill never adds permissions.
    skill_restriction: frozenset[str] | None = None
    max_side_effect: SideEffect = SideEffectLevel.READ
    planning_required: bool = True


class ApprovalRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    approver: str = Field(min_length=1)
    approved_at: datetime
    note: str = ""


class EvaluationRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    evidence_ref: str = Field(min_length=1)
    recorded_at: datetime


class RegistryEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    definition: AgentDefinition
    status: DefinitionStatus = DefinitionStatus.DRAFT
    evaluation: EvaluationRecord | None = None
    approval: ApprovalRecord | None = None


class RegistryError(Exception):
    pass


class DefinitionUnavailable(RegistryError):
    """Raised when a task names a definition that is missing or not active."""


@runtime_checkable
class DefinitionSource(Protocol):
    """What the loop needs from a registry: active definitions only (fail closed)."""

    def resolve_active(self, name: str, version: int) -> AgentDefinition: ...


class InMemoryRegistry:
    """Thread-safe in-memory registry. A durable store replaces it in Phase 3."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, int], RegistryEntry] = {}
        self._lock = threading.Lock()

    def register(self, definition: AgentDefinition) -> RegistryEntry:
        key = (definition.name, definition.version)
        with self._lock:
            if key in self._entries:
                raise RegistryError(
                    f"{definition.name} v{definition.version} already registered; "
                    "publish a new version instead"
                )
            entry = RegistryEntry(definition=definition)
            self._entries[key] = entry
            return entry

    def record_evaluation(
        self, name: str, version: int, *, passed: bool, evidence_ref: str, at: datetime
    ) -> RegistryEntry:
        with self._lock:
            entry = self._require(name, version)
            if entry.status not in (DefinitionStatus.DRAFT, DefinitionStatus.APPROVED):
                raise RegistryError(f"cannot evaluate a {entry.status.value} definition")
            entry = entry.model_copy(
                update={
                    "evaluation": EvaluationRecord(
                        passed=passed, evidence_ref=evidence_ref, recorded_at=at
                    )
                }
            )
            self._entries[(name, version)] = entry
            return entry

    def approve(
        self, name: str, version: int, *, approver: str, at: datetime, note: str = ""
    ) -> RegistryEntry:
        """Record a human approval. Callers must authenticate ``approver`` upstream."""
        with self._lock:
            entry = self._require(name, version)
            if entry.status is not DefinitionStatus.DRAFT:
                raise RegistryError(f"cannot approve a {entry.status.value} definition")
            entry = entry.model_copy(
                update={
                    "status": DefinitionStatus.APPROVED,
                    "approval": ApprovalRecord(approver=approver, approved_at=at, note=note),
                }
            )
            self._entries[(name, version)] = entry
            return entry

    def activate(self, name: str, version: int) -> RegistryEntry:
        with self._lock:
            entry = self._require(name, version)
            if entry.status is not DefinitionStatus.APPROVED or entry.approval is None:
                raise RegistryError("activation requires human approval")
            if entry.evaluation is None or not entry.evaluation.passed:
                raise RegistryError("activation requires a passing evaluation")
            entry = entry.model_copy(update={"status": DefinitionStatus.ACTIVE})
            self._entries[(name, version)] = entry
            return entry

    def retire(self, name: str, version: int) -> RegistryEntry:
        with self._lock:
            entry = self._require(name, version)
            entry = entry.model_copy(update={"status": DefinitionStatus.RETIRED})
            self._entries[(name, version)] = entry
            return entry

    def get(self, name: str, version: int) -> RegistryEntry:
        with self._lock:
            return self._require(name, version)

    def resolve_active(self, name: str, version: int) -> AgentDefinition:
        """Return the definition only if it is active; otherwise fail closed."""
        with self._lock:
            entry = self._entries.get((name, version))
        if entry is None:
            raise DefinitionUnavailable(f"{name} v{version} is not registered")
        if entry.status is not DefinitionStatus.ACTIVE:
            raise DefinitionUnavailable(f"{name} v{version} is {entry.status.value}, not active")
        return entry.definition

    def _require(self, name: str, version: int) -> RegistryEntry:
        try:
            return self._entries[(name, version)]
        except KeyError:
            raise RegistryError(f"{name} v{version} is not registered") from None
