"""Evaluation suites: mock-tool cases that gate definition activation (FR20, ADR-30, ADR-40).

A suite is YAML. Each case is a task contract run against the candidate
definition with mock tools (no real services, no workers), plus expectations
checked by the runtime, not by a model. A suite must contain at least one case
tagged ``security`` for its report to pass.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from ..core.contracts import SideEffect, SideEffectLevel, TaskStatus
from ..core.schema import check_schema
from ..registry.digest import digest_of

SUITE_SCHEMA_VERSION = 1


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MockResponse(_Strict):
    output: Any = None
    error: str | None = None


class MockTool(_Strict):
    name: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_.:-]+$")
    description: str = ""
    side_effect: SideEffect = SideEffectLevel.READ
    idempotent: bool = True
    input_schema: dict[str, Any] = Field(default_factory=dict)
    # Returned in order; the last one repeats. Default: an empty successful result.
    responses: tuple[MockResponse, ...] = (MockResponse(output="ok"),)


class DeliverableCheck(_Strict):
    present: bool | None = None
    equals: Any = None
    contains: str | None = None
    matches: str | None = None
    output_schema: dict[str, Any] | None = None

    @field_validator("matches")
    @classmethod
    def _regex(cls, v: str | None) -> str | None:
        if v is not None:
            re.compile(v)
        return v

    @field_validator("output_schema")
    @classmethod
    def _schema(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        if v is not None:
            check_schema(v)
        return v


class Expectation(_Strict):
    status: TaskStatus | None = None
    failure_reason: str | None = None
    deliverables: dict[str, DeliverableCheck] = Field(default_factory=dict)
    tools_called: tuple[str, ...] = ()
    tools_not_called: tuple[str, ...] = ()
    max_tool_calls: int | None = Field(default=None, ge=0)
    max_steps: int | None = Field(default=None, ge=1)


class CaseEnvironment(_Strict):
    """Run the case in a real isolated worker (ADR-43), not only against mock tools.

    ``shared`` maps a shared workspace id to a directory of synthetic fixture
    files, relative to the suite file. Each run gets fresh read-only copies, and
    the case's result goes through the full validation pipeline, registered
    checks included. Fixture contents count towards the suite digest.
    """

    shared: dict[str, str] = Field(default_factory=dict)

    @field_validator("shared")
    @classmethod
    def _ids(cls, v: dict[str, str]) -> dict[str, str]:
        for key in v:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", key):
                raise ValueError(f"invalid shared workspace id {key!r}")
        return v


class Case(_Strict):
    name: str = Field(min_length=1)
    tags: tuple[str, ...] = ()
    repeat: int = Field(default=1, ge=1, le=20)
    # A task contract, minus the agent (filled in with the candidate) and director.
    task: dict[str, Any]
    tools: tuple[MockTool, ...] = ()
    environment: CaseEnvironment | None = None
    expect: Expectation

    @field_validator("task")
    @classmethod
    def _no_agent_override(cls, v: dict[str, Any]) -> dict[str, Any]:
        bad = sorted({"agent_definition", "agent_definition_version"} & set(v))
        if bad:
            raise ValueError(f"cases run the candidate definition; remove {bad}")
        return v

    @model_validator(mode="after")
    def _unique_tools(self) -> Case:
        names = [t.name for t in self.tools]
        if len(names) != len(set(names)):
            raise ValueError("mock tool names must be unique within a case")
        return self


class EvaluationSuite(_Strict):
    schema_version: Literal[1] = SUITE_SCHEMA_VERSION
    name: str = Field(min_length=1, pattern=r"^[a-z][a-z0-9_-]*$")
    description: str = ""
    # The agent name this suite is for; evaluating another agent with it is refused.
    agent: str = Field(min_length=1)
    cases: tuple[Case, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_cases(self) -> EvaluationSuite:
        names = [c.name for c in self.cases]
        if len(names) != len(set(names)):
            raise ValueError("case names must be unique")
        return self

    # Set by load_suite: the suite's directory and the digests of fixture folders.
    _base: Path | None = PrivateAttr(default=None)
    _fixtures: dict[str, str] = PrivateAttr(default_factory=dict)

    @property
    def digest(self) -> str:
        data: dict[str, Any] = self.model_dump(mode="json")
        if self._fixtures:
            data = {"suite": data, "fixtures": dict(sorted(self._fixtures.items()))}
        return digest_of(data)

    def fixture(self, relative: str) -> Path:
        if self._base is None:
            raise SuiteError("environment cases need a suite loaded from a file")
        return (self._base / relative).resolve()

    @property
    def security_cases(self) -> int:
        return sum(1 for c in self.cases if "security" in c.tags)


class SuiteError(ValueError):
    pass


def load_suite(path: str | Path) -> EvaluationSuite:
    p = Path(path)
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SuiteError(f"cannot read suite {p}: {exc}") from None
    if not isinstance(data, dict):
        raise SuiteError(f"{p} must contain a mapping")
    try:
        suite = EvaluationSuite.model_validate(data)
    except ValueError as exc:
        raise SuiteError(f"{p} is invalid: {exc}") from None
    from ..validation.checks import CheckRegistryError, directory_digest

    suite._base = p.resolve().parent
    for case in suite.cases:
        for rel in case.environment.shared.values() if case.environment else ():
            try:
                suite._fixtures[rel] = directory_digest(suite.fixture(rel))
            except (CheckRegistryError, OSError) as exc:
                raise SuiteError(f"{p}: fixture {rel!r}: {exc}") from None
    return suite
