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
    # Allowed only after a person approves this exact call (ADR-39).
    needs_approval: bool = False

    @classmethod
    def allow(cls) -> Decision:
        return cls(True, "allowed")

    @classmethod
    def approval(cls, reason: str) -> Decision:
        return cls(True, reason, needs_approval=True)

    @classmethod
    def deny(cls, reason: str) -> Decision:
        return cls(False, reason)


@dataclass(frozen=True)
class RiskClass:
    """Rules an operator attaches to a task risk class (ADR-08, ADR-39)."""

    # Side-effect level from which every call needs human approval (None: no extra rule).
    approval_at: SideEffectLevel | None = None
    # Results must pass the independent validator.
    independent_review: bool = False
    # Registered checks every result of this class must pass (ADR-43).
    checks: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentValidationRule:
    """Validation an operator requires for every task run by one agent (ADR-43).

    Keyed by agent name in operator configuration, so a director cannot avoid it
    by choosing a lower risk class.
    """

    checks: tuple[str, ...] = ()
    independent_review: bool = False


DEFAULT_RISK_CLASSES: dict[str, RiskClass] = {
    "low": RiskClass(),
    "medium": RiskClass(independent_review=True),
    "high": RiskClass(approval_at=SideEffectLevel.MODIFY, independent_review=True),
}


@dataclass(frozen=True)
class GlobalPolicy:
    """Mandatory deployment-wide ceiling (ADR-29). Lower layers can only narrow it."""

    max_side_effect: SideEffectLevel = SideEffectLevel.EXECUTE
    denied_tools: frozenset[str] = frozenset()
    # Deployment-wide approval threshold (None: only risk classes and tasks add approvals).
    approval_at: SideEffectLevel | None = SideEffectLevel.EXECUTE
    risk_classes: tuple[tuple[str, RiskClass], ...] = tuple(DEFAULT_RISK_CLASSES.items())
    agent_rules: tuple[tuple[str, AgentValidationRule], ...] = ()

    def risk_class(self, name: str) -> RiskClass | None:
        return dict(self.risk_classes).get(name)

    def agent_rule(self, name: str) -> AgentValidationRule:
        return dict(self.agent_rules).get(name, AgentValidationRule())


@dataclass(frozen=True)
class EffectiveScope:
    """The narrowed result of definition and task policy for one task (ADR-29)."""

    executable_tools: frozenset[str]
    discoverable_tools: frozenset[str] | None
    max_side_effect: SideEffectLevel
    # Lowest side-effect level that needs human approval; None means never.
    approval_at: SideEffectLevel | None
    independent_review: bool = False
    # Check ids policy requires (risk class and agent rule), beyond the task's own.
    required_checks: frozenset[str] = frozenset()

    @classmethod
    def for_task(
        cls,
        definition: AgentDefinition,
        contract: TaskContract,
        global_policy: GlobalPolicy | None = None,
    ) -> EffectiveScope:
        top = global_policy or GlobalPolicy()
        risk = top.risk_class(contract.risk_policy.risk_class)
        if risk is None:
            raise UnknownRiskClass(
                f"risk class '{contract.risk_policy.risk_class}' is not configured "
                f"(known: {sorted(dict(top.risk_classes))})"
            )
        executable = contract.capability_scope.allowed_tools - top.denied_tools
        if definition.tool_restriction is not None:
            executable = executable & definition.tool_restriction
        thresholds = [t for t in (top.approval_at, risk.approval_at) if t is not None]
        if contract.risk_policy.requires_human_approval:
            thresholds.append(SideEffectLevel.PREPARE)
        return cls(
            executable_tools=frozenset(executable),
            discoverable_tools=definition.tool_restriction,
            max_side_effect=min(
                top.max_side_effect,
                definition.max_side_effect,
                contract.capability_scope.max_side_effect,
            ),
            approval_at=min(thresholds) if thresholds else None,
            independent_review=(
                contract.validation_policy.independent_review
                or risk.independent_review
                or top.agent_rule(definition.name).independent_review
            ),
            required_checks=frozenset(risk.checks)
            | frozenset(top.agent_rule(definition.name).checks),
        )

    def needs_approval(self, level: SideEffectLevel) -> bool:
        return self.approval_at is not None and level >= self.approval_at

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
        problem = validate_arguments(spec.input_schema, arguments)
        if problem:
            return Decision.deny(f"invalid arguments for '{spec.name}': {problem}")
        if scope.needs_approval(spec.side_effect):
            # Checked last: only a call that is otherwise fully allowed is put to a person.
            return Decision.approval(
                f"tool '{spec.name}' ({spec.side_effect.name}) needs human approval at "
                f"{scope.approval_at.name} and above"  # type: ignore[union-attr]
            )
        return Decision.allow()


class UnknownRiskClass(ValueError):
    """The task names a risk class the operator has not configured (fail closed)."""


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
