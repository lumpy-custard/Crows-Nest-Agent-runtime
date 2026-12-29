"""Crows Nest generic agent runtime.

The standalone core runs without any Crows Nest service; integrations are
adapters behind the interfaces in :mod:`crowsnest_runtime.core.ports`.
"""

from .core.contracts import (
    CapabilityScope,
    Deliverable,
    Event,
    Limits,
    Priority,
    Result,
    RiskPolicy,
    SideEffectLevel,
    TaskContract,
    TaskStatus,
    ValidationPolicy,
    ValidationStatus,
)
from .core.loop import AgentRuntime
from .core.ports import ModelRef, ModelRequest, ModelResponse, ToolSpec
from .registry.definitions import AgentDefinition, AgentRole, InMemoryRegistry

__version__ = "0.10.0"

__all__ = [
    "AgentDefinition",
    "AgentRole",
    "AgentRuntime",
    "CapabilityScope",
    "Deliverable",
    "Event",
    "InMemoryRegistry",
    "Limits",
    "ModelRef",
    "ModelRequest",
    "ModelResponse",
    "Priority",
    "Result",
    "RiskPolicy",
    "SideEffectLevel",
    "TaskContract",
    "TaskStatus",
    "ToolSpec",
    "ValidationPolicy",
    "ValidationStatus",
]
