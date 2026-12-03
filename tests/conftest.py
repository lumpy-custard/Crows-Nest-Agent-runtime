from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from crowsnest_runtime import (
    AgentDefinition,
    AgentRuntime,
    CapabilityScope,
    Deliverable,
    InMemoryRegistry,
    ModelRef,
    ModelResponse,
    SideEffectLevel,
    TaskContract,
    ToolSpec,
)
from crowsnest_runtime.adapters.models import FixedModelRouter, ScriptedModel
from crowsnest_runtime.adapters.sinks import InMemoryEventSink
from crowsnest_runtime.adapters.tools import LocalToolCatalogue
from crowsnest_runtime.core.ports import ToolOutcomeUnknown

MODEL = ModelRef(provider="fake", name="scripted", version="1")
T0 = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)


class FixedClock:
    """Advances one millisecond per reading so event times are deterministic."""

    def __init__(self, start: datetime = T0) -> None:
        self._t = start

    def now(self) -> datetime:
        self._t += timedelta(milliseconds=1)
        return self._t


def make_definition(**overrides: Any) -> AgentDefinition:
    fields: dict[str, Any] = {
        "name": "researcher",
        "version": 1,
        "model": MODEL,
        "system_prompt": "You are a careful research specialist.",
        "max_side_effect": SideEffectLevel.MODIFY,
    }
    fields.update(overrides)
    return AgentDefinition(**fields)


def activate(registry: InMemoryRegistry, definition: AgentDefinition) -> None:
    registry.register(definition)
    registry.record_evaluation(
        definition.name, definition.version, passed=True, evidence_ref="evals/mock-1", at=T0
    )
    registry.approve(definition.name, definition.version, approver="operator", at=T0)
    registry.activate(definition.name, definition.version)


def make_contract(**overrides: Any) -> TaskContract:
    fields: dict[str, Any] = {
        "director_id": "penny",
        "agent_definition": "researcher",
        "agent_definition_version": 1,
        "objective": "Summarise the synthetic reconciliation dataset.",
        "deliverables": (Deliverable(name="summary"),),
        "completion_criteria": ("Summary cites at least one source",),
        "capability_scope": CapabilityScope(
            allowed_tools=frozenset({"search"}), max_side_effect=SideEffectLevel.READ
        ),
    }
    fields.update(overrides)
    return TaskContract(**fields)


def plan(*steps: str) -> ModelResponse:
    return ModelResponse(kind="plan", plan=steps or ("search", "summarise"), tokens_used=10)


def call(tool: str, **arguments: Any) -> ModelResponse:
    return ModelResponse(kind="tool_call", tool_name=tool, arguments=arguments, tokens_used=10)


def final(**deliverables: Any) -> ModelResponse:
    return ModelResponse(kind="final", deliverables=deliverables, tokens_used=10)


@pytest.fixture
def catalogue() -> LocalToolCatalogue:
    cat = LocalToolCatalogue()
    cat.register(
        ToolSpec(
            name="search",
            description="Search the synthetic dataset",
            side_effect=SideEffectLevel.READ,
            input_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
                "additionalProperties": False,
            },
        ),
        lambda args: [{"source": "doc-1", "text": f"result for {args['query']}"}],
    )
    cat.register(
        ToolSpec(name="write_note", side_effect=SideEffectLevel.MODIFY),
        lambda args: "written",
    )

    def pay(args: dict[str, Any]) -> Any:
        raise ToolOutcomeUnknown("connection reset after request was sent")

    cat.register(
        ToolSpec(name="pay_invoice", side_effect=SideEffectLevel.EXECUTE, idempotent=False), pay
    )
    return cat


@pytest.fixture
def registry() -> InMemoryRegistry:
    reg = InMemoryRegistry()
    activate(reg, make_definition())
    return reg


@pytest.fixture
def sink() -> InMemoryEventSink:
    return InMemoryEventSink()


@pytest.fixture
def build(registry, catalogue, sink):
    """Return a factory: build(script) -> (runtime, model)."""

    def _build(script, **kwargs):
        model = ScriptedModel(script)
        runtime = AgentRuntime(
            registry=kwargs.pop("registry", registry),
            models=FixedModelRouter({MODEL: model}),
            tools=kwargs.pop("tools", [catalogue]),
            events=sink,
            clock=FixedClock(),
            **kwargs,
        )
        return runtime, model

    return _build


def passing_report(definition):
    """A structurally valid, passing evaluation report bound to ``definition``.

    For tests that need an activatable definition; real reports come from
    ``crowsnest_runtime.evaluation.run_suite``.
    """
    from crowsnest_runtime.evaluation import CaseResult, EvaluationReport, RunResult
    from crowsnest_runtime.registry.digest import definition_digest

    return EvaluationReport(
        agent=definition.name,
        version=definition.version,
        definition_digest=definition_digest(definition),
        model=str(definition.model),
        suite="test-suite",
        suite_digest="sha256:" + "0" * 64,
        started_at=T0,
        finished_at=T0,
        cases=(
            CaseResult(
                name="security",
                tags=("security",),
                passed=True,
                runs=(RunResult(status="completed"),),
            ),
        ),
        security_cases=1,
        passed=True,
    )


def sign_off_agent_file(path, approver: str = "op") -> None:
    """Append an activation block backed by a passing report written next to the file."""
    from pathlib import Path

    from crowsnest_runtime.config.loader import load_agent_file

    path = Path(path)
    definition = load_agent_file(path).agent
    report = path.with_suffix(".report.json")
    report.write_text(passing_report(definition).model_dump_json(indent=2))
    with path.open("a") as fh:
        fh.write(
            f"\nactivation: {{approved_by: {approver}, approved_at: 2026-12-02T00:00:00Z, "
            f"evaluation_report: {report.name}}}\n"
        )
