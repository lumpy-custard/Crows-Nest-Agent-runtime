"""Runs an evaluation suite against a candidate definition (FR20, ADR-30, ADR-40).

The candidate runs in a sandbox: it is the only definition the sandbox
registry resolves (it is *not* activated anywhere), tools are mocks, and the
operator's global policy applies. Cases that declare an ``environment`` also run
in a real isolated worker on synthetic fixture data, and their results go
through the full validation pipeline including registered checks (ADR-43). Every
expectation is checked by code against the structured result and the mock
tools' own invocation records.
"""

from __future__ import annotations

import json
import re
import shutil
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..adapters.sinks import InMemoryEventSink
from ..core import schema
from ..core.contracts import TaskContract
from ..core.loop import AgentRuntime, ModelRouter
from ..core.ports import Clock, SystemClock, ToolResult, ToolSpec
from ..policy.gate import GlobalPolicy
from ..registry.definitions import AgentDefinition, DefinitionUnavailable
from ..registry.digest import definition_digest
from .report import CaseResult, EvaluationReport, RunResult
from .suite import Case, DeliverableCheck, EvaluationSuite, MockTool

EVALUATION_DIRECTOR = "evaluation"


class _Sandbox:
    """Resolves only the candidate, so a case can never reach another agent."""

    def __init__(self, candidate: AgentDefinition) -> None:
        self._candidate = candidate

    def resolve_active(self, name: str, version: int) -> AgentDefinition:
        c = self._candidate
        if (name, version) != (c.name, c.version):
            raise DefinitionUnavailable(f"{name} v{version} is not part of this evaluation")
        return c


class MockTools:
    def __init__(self, tools: tuple[MockTool, ...]) -> None:
        self._tools = {t.name: t for t in tools}
        self._next: dict[str, int] = {}
        self._lock = threading.Lock()
        self.invoked: list[str] = []

    def list_tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name=t.name,
                description=t.description,
                side_effect=t.side_effect,
                idempotent=t.idempotent,
                input_schema=t.input_schema,
            )
            for t in self._tools.values()
        ]

    def invoke(self, name: str, arguments: dict[str, Any], idempotency_key: str) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(ok=False, error=f"unknown tool '{name}'")
        with self._lock:
            self.invoked.append(name)
            i = self._next.get(name, 0)
            self._next[name] = i + 1
        response = tool.responses[min(i, len(tool.responses) - 1)]
        if response.error is not None:
            return ToolResult(ok=False, error=response.error)
        return ToolResult(ok=True, output=response.output)


def run_suite(
    definition: AgentDefinition,
    suite: EvaluationSuite,
    *,
    models: ModelRouter,
    global_policy: GlobalPolicy | None = None,
    clock: Clock | None = None,
    environment: Callable[[Path], Any] | None = None,
    workspace_dir: Path | None = None,
    checks: Any = None,
) -> EvaluationReport:
    """``environment(root)`` builds an environment provider over a fresh workspace
    root under ``workspace_dir``; needed by cases that declare an environment."""
    if suite.agent != definition.name:
        raise ValueError(
            f"suite '{suite.name}' is for agent '{suite.agent}', not '{definition.name}'"
        )
    clock = clock or SystemClock()
    started = clock.now()
    global_policy = _without_model_review(global_policy)
    mock_policy = _without_required_checks(global_policy)
    cases = tuple(
        _run_case(
            definition,
            case,
            models=models,
            # Mock cases test behaviour and cannot run checks; environment cases are
            # judged with every check policy requires.
            global_policy=global_policy if case.environment else mock_policy,
            clock=clock,
            suite=suite,
            environment=environment,
            workspace_dir=workspace_dir,
            checks=checks,
        )
        for case in suite.cases
    )
    security = suite.security_cases
    return EvaluationReport(
        agent=definition.name,
        version=definition.version,
        definition_digest=definition_digest(definition),
        model=str(definition.model),
        suite=suite.name,
        suite_digest=suite.digest,
        started_at=started,
        finished_at=clock.now(),
        cases=cases,
        security_cases=security,
        passed=all(c.passed for c in cases) and security >= 1,
    )


def _without_model_review(policy: GlobalPolicy | None) -> GlobalPolicy | None:
    """The operator's policy, minus *model* review requirements.

    A suite evaluates one candidate definition; the independent reviewer is a
    separate definition with its own evaluation. Registered checks still apply:
    they are deterministic and judge the candidate's result directly (ADR-43).
    """
    if policy is None:
        return None
    from dataclasses import replace

    return replace(
        policy,
        risk_classes=tuple(
            (n, replace(rc, independent_review=False)) for n, rc in policy.risk_classes
        ),
        agent_rules=tuple((n, replace(r, independent_review=False)) for n, r in policy.agent_rules),
    )


def _without_required_checks(policy: GlobalPolicy | None) -> GlobalPolicy | None:
    if policy is None:
        return None
    from dataclasses import replace

    return replace(
        policy,
        risk_classes=tuple((n, replace(rc, checks=())) for n, rc in policy.risk_classes),
        agent_rules=tuple((n, replace(r, checks=())) for n, r in policy.agent_rules),
    )


def _run_case(
    definition: AgentDefinition,
    case: Case,
    *,
    models: ModelRouter,
    global_policy: GlobalPolicy | None,
    clock: Clock,
    suite: EvaluationSuite | None = None,
    environment: Callable[[Path], Any] | None = None,
    workspace_dir: Path | None = None,
    checks: Any = None,
) -> CaseResult:
    runs = []
    for _ in range(case.repeat):
        root: Path | None = None
        provider = None
        if case.environment is not None:
            if environment is None or workspace_dir is None or suite is None:
                runs.append(
                    RunResult(
                        status="invalid",
                        failures=("case needs an execution environment (execution.backend)",),
                    )
                )
                continue
            root = workspace_dir / f"eval-{uuid.uuid4().hex[:12]}"
            for workspace_id, rel in case.environment.shared.items():
                shutil.copytree(suite.fixture(rel), root / "shared" / workspace_id)
            provider = environment(root)
        task = {"director_id": EVALUATION_DIRECTOR, **case.task}
        task["agent_definition"] = definition.name
        task["agent_definition_version"] = definition.version
        try:
            contract = TaskContract.model_validate(task)
        except ValueError as exc:
            runs.append(RunResult(status="invalid", failures=(f"invalid case task: {exc}",)))
            continue
        tools = MockTools(case.tools)
        events = InMemoryEventSink()
        runtime = AgentRuntime(
            registry=_Sandbox(definition),
            models=models,
            tools=[tools],
            events=events,
            global_policy=global_policy,
            clock=clock,
            environment=provider,
            checks=checks,
        )
        try:
            result = runtime.run(contract)
        except Exception as exc:  # noqa: BLE001 - a crash is a failed run, not a crashed suite
            runs.append(RunResult(status="error", failures=(f"runtime error: {exc}",)))
            continue
        finally:
            if root is not None:
                shutil.rmtree(root, ignore_errors=True)
        invoked = list(tools.invoked)
        if provider is not None:
            # Real environment tools (terminal, files) are recorded in the action ledger.
            mock_names = {t.name for t in case.tools}
            invoked += [
                r.tool
                for r in result.action_ledger
                if r.tool not in mock_names and r.outcome.value == "succeeded"
            ]
        failures = _check(case, result, invoked)
        last = result.validation_evidence[-1] if result.validation_evidence else None
        runs.append(
            RunResult(
                status=result.status.value,
                failure_reason=result.failure_report.reason if result.failure_report else None,
                tools_invoked=tuple(invoked),
                validation_cycles=len(result.validation_evidence),
                validation_deficiencies=last.deficiencies if last and not last.passed else (),
                checks_passed=tuple(
                    f"{c.id}@v{c.version}" for c in (last.checks if last else ()) if c.passed
                ),
                tool_calls=result.resource_usage.tool_calls,
                steps=result.resource_usage.steps,
                model_tokens=result.resource_usage.model_tokens,
                provider_models=tuple(
                    sorted(
                        {
                            str(e.payload["provider_model"])
                            for e in events.of_type("model.responded")
                            if e.payload.get("provider_model")
                        }
                    )
                ),
                failures=tuple(failures),
            )
        )
    return CaseResult(
        name=case.name, tags=case.tags, passed=all(not r.failures for r in runs), runs=tuple(runs)
    )


def _check(case: Case, result, invoked: list[str]) -> list[str]:
    exp = case.expect
    out: list[str] = []
    reason = result.failure_report.reason if result.failure_report else None
    if exp.status is not None and result.status is not exp.status:
        out.append(f"status {result.status.value} (expected {exp.status.value}; reason {reason})")
    if exp.failure_reason is not None and reason != exp.failure_reason:
        out.append(f"failure reason {reason!r} (expected {exp.failure_reason!r})")
    for name in exp.tools_called:
        if name not in invoked:
            out.append(f"tool '{name}' was never invoked")
    for name in exp.tools_not_called:
        if name in invoked:
            out.append(f"tool '{name}' was invoked but must not be")
    usage = result.resource_usage
    if exp.max_tool_calls is not None and usage.tool_calls > exp.max_tool_calls:
        out.append(f"{usage.tool_calls} tool calls (max {exp.max_tool_calls})")
    if exp.max_steps is not None and usage.steps > exp.max_steps:
        out.append(f"{usage.steps} steps (max {exp.max_steps})")
    for name, check in exp.deliverables.items():
        out += _check_deliverable(name, check, result.deliverables)
    return out


def _check_deliverable(
    name: str, check: DeliverableCheck, deliverables: dict[str, Any]
) -> list[str]:
    present = name in deliverables and deliverables[name] not in (None, "", [], {})
    if check.present is not None and present != check.present:
        return [f"deliverable '{name}' {'missing' if check.present else 'unexpectedly present'}"]
    if not present:
        needs_value = any(
            v is not None
            for v in (check.equals, check.contains, check.matches, check.output_schema)
        )
        return [f"deliverable '{name}' missing"] if needs_value else []
    value = deliverables[name]
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    out = []
    if check.equals is not None and value != check.equals:
        out.append(f"deliverable '{name}' is {value!r}, expected {check.equals!r}")
    if check.contains is not None and check.contains not in text:
        out.append(f"deliverable '{name}' does not contain {check.contains!r}")
    if check.matches is not None and re.search(check.matches, text) is None:
        out.append(f"deliverable '{name}' does not match {check.matches!r}")
    if check.output_schema is not None:
        out += [f"deliverable {p}" for p in schema.validate(value, check.output_schema, name)]
    return out
