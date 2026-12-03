"""Policy gate: authorises tool use outside the model (FR08, ADR-11, ADR-18, ADR-25).

Every rule here is enforced regardless of what the model asks for. Anything not
explicitly granted is denied.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..core.contracts import SideEffectLevel, TaskContract
from ..core.ports import ToolSpec
from ..registry.definitions import AgentDefinition

_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list, tuple),
    "null": (type(None),),
}


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str

    @classmethod
    def allow(cls) -> Decision:
        return cls(True, "allowed")

    @classmethod
    def deny(cls, reason: str) -> Decision:
        return cls(False, reason)


@dataclass(frozen=True)
class GlobalPolicy:
    """Mandatory deployment-wide ceiling (ADR-29). Lower layers can only narrow it."""

    max_side_effect: SideEffectLevel = SideEffectLevel.EXECUTE
    denied_tools: frozenset[str] = frozenset()


@dataclass(frozen=True)
class EffectiveScope:
    """The narrowed result of definition and task policy for one task (ADR-29)."""

    executable_tools: frozenset[str]
    discoverable_tools: frozenset[str] | None
    max_side_effect: SideEffectLevel
    approval_required_above_read: bool

    @classmethod
    def for_task(
        cls,
        definition: AgentDefinition,
        contract: TaskContract,
        global_policy: GlobalPolicy | None = None,
    ) -> EffectiveScope:
        top = global_policy or GlobalPolicy()
        executable = contract.capability_scope.allowed_tools - top.denied_tools
        if definition.tool_restriction is not None:
            executable = executable & definition.tool_restriction
        return cls(
            executable_tools=frozenset(executable),
            discoverable_tools=definition.tool_restriction,
            max_side_effect=min(
                top.max_side_effect,
                definition.max_side_effect,
                contract.capability_scope.max_side_effect,
            ),
            approval_required_above_read=contract.risk_policy.requires_human_approval,
        )

    def may_discover(self, name: str) -> bool:
        return self.discoverable_tools is None or name in self.discoverable_tools


class PolicyGate:
    """Stateless authoriser for a single proposed tool call."""

    def authorise(
        self,
        scope: EffectiveScope,
        spec: ToolSpec | None,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> Decision:
        if spec is None:
            return Decision.deny(f"tool '{tool_name}' is not in the discovered catalogue")
        if spec.name not in scope.executable_tools:
            return Decision.deny(f"tool '{spec.name}' is not granted to this task")
        if spec.side_effect > scope.max_side_effect:
            return Decision.deny(
                f"tool '{spec.name}' needs {spec.side_effect.name} but the task allows "
                f"at most {scope.max_side_effect.name}"
            )
        if scope.approval_required_above_read and spec.side_effect > SideEffectLevel.READ:
            # No approval workflow exists yet (Phase 4): fail closed.
            return Decision.deny(
                f"tool '{spec.name}' requires human approval, which is unavailable"
            )
        problem = validate_arguments(spec.input_schema, arguments)
        if problem:
            return Decision.deny(f"invalid arguments for '{spec.name}': {problem}")
        return Decision.allow()


def validate_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> str | None:
    """Minimal object-schema check: required keys, unknown keys and top-level types.

    Full JSON Schema validation is deferred; this subset covers the fields the
    gate needs to reject malformed or smuggled arguments.
    """
    if not isinstance(arguments, dict):
        return "arguments must be an object"
    if not schema:
        return None
    props: dict[str, Any] = schema.get("properties", {})
    for key in schema.get("required", []):
        if key not in arguments:
            return f"missing required argument '{key}'"
    if schema.get("additionalProperties", True) is False:
        extra = sorted(set(arguments) - set(props))
        if extra:
            return f"unexpected argument(s) {extra}"
    for key, value in arguments.items():
        expected = props.get(key, {}).get("type")
        if expected is None:
            continue
        names = expected if isinstance(expected, list) else [expected]
        types = tuple(t for n in names for t in _JSON_TYPES.get(n, ()))
        if not types:
            continue
        if isinstance(value, bool) and bool not in types:
            return f"argument '{key}' must be {expected}"
        if not isinstance(value, types):
            return f"argument '{key}' must be {expected}"
    return None
