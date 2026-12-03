"""Definition proposals by agents (FR02, ADR-05, ADR-40).

An agent granted ``registry.propose_definition`` (a PREPARE action, so the
policy gate governs it like any tool) can submit a new definition version. It
always lands as a draft attributed to the proposing task; evaluation, approval
and activation remain human steps.
"""

from __future__ import annotations

from typing import Any, Protocol

from pydantic import ValidationError

from ..core.contracts import SideEffectLevel
from ..core.ports import ToolResult, ToolSpec
from .definitions import AgentDefinition
from .digest import definition_digest

PROPOSE_TOOL = "registry.propose_definition"


class _ProposalSink(Protocol):
    def propose(self, definition: AgentDefinition, *, proposed_by: str, rationale: str = ""): ...

    def get(self, name: str, version: int): ...


class DefinitionProposalTool:
    def __init__(self, registry: _ProposalSink) -> None:
        self._registry = registry

    def list_tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name=PROPOSE_TOOL,
                description=(
                    "Propose a new agent definition version for human review. It is stored as "
                    "a draft and cannot run until it is evaluated, approved and activated by "
                    "people. 'definition' uses the same fields as an agent definition file."
                ),
                side_effect=SideEffectLevel.PREPARE,
                input_schema={
                    "type": "object",
                    "properties": {
                        "definition": {"type": "object"},
                        "rationale": {"type": "string"},
                    },
                    "required": ["definition", "rationale"],
                    "additionalProperties": False,
                },
            )
        ]

    def invoke(self, name: str, arguments: dict[str, Any], idempotency_key: str) -> ToolResult:
        if name != PROPOSE_TOOL:
            return ToolResult(ok=False, error=f"unknown tool '{name}'")
        try:
            definition = AgentDefinition.model_validate(arguments["definition"])
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()[:5]
            )
            return ToolResult(ok=False, error=f"invalid definition: {problems}")
        task = idempotency_key.rsplit(":", 1)[0]
        proposer = f"agent:task:{task}"
        rationale = str(arguments.get("rationale", ""))[:2_000]
        try:
            record = self._registry.propose(definition, proposed_by=proposer, rationale=rationale)
        except Exception as exc:  # noqa: BLE001
            # A retry of the same call is fine; anything else is a real conflict.
            try:
                existing = self._registry.get(definition.name, definition.version)
            except Exception:  # noqa: BLE001
                return ToolResult(ok=False, error=str(exc))
            same = existing.proposed_by == proposer and existing.digest == definition_digest(
                definition
            )
            if not same:
                return ToolResult(ok=False, error=str(exc), conflict=True)
            record = existing
        return ToolResult(
            ok=True,
            output={
                "name": record.definition.name,
                "version": record.definition.version,
                "status": record.status.value,
                "digest": record.digest,
                "next_step": "awaiting human evaluation and approval",
            },
        )
