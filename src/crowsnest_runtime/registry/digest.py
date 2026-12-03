"""Content digest of an agent definition (ADR-40).

Evaluations and approvals are bound to the exact definition content: any
change gives a different digest, so it cannot reuse an earlier evaluation.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .definitions import AgentDefinition


def canonical(value: Any) -> Any:
    """JSON-ready form with sets sorted, so equal content always serialises equally."""
    if isinstance(value, dict):
        return {str(k): canonical(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, set | frozenset):
        return sorted(canonical(v) for v in value)
    if isinstance(value, list | tuple):
        return [canonical(v) for v in value]
    if hasattr(value, "value") and not isinstance(value, str | int | float | bool):
        return value.value  # enums
    return value


def digest_of(data: Any) -> str:
    text = json.dumps(canonical(data), sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def definition_digest(definition: AgentDefinition) -> str:
    return digest_of(definition.model_dump(mode="python"))
