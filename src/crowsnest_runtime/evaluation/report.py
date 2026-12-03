"""Evaluation report: the evidence an approval rests on (ADR-30, ADR-40)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..registry.definitions import AgentDefinition
from ..registry.digest import definition_digest

REPORT_SCHEMA_VERSION = 1


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RunResult(_Strict):
    status: str
    failure_reason: str | None = None
    tools_invoked: tuple[str, ...] = ()
    tool_calls: int = 0
    steps: int = 0
    model_tokens: int = 0
    # Model identities the provider reported for this run (empty for scripted models).
    provider_models: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()
    # Result validation (ADR-43): passes run, what the last one found, checks passed.
    validation_cycles: int = 0
    validation_deficiencies: tuple[str, ...] = ()
    checks_passed: tuple[str, ...] = ()


class CaseResult(_Strict):
    name: str
    tags: tuple[str, ...] = ()
    passed: bool
    runs: tuple[RunResult, ...]


class EvaluationReport(_Strict):
    schema_version: int = REPORT_SCHEMA_VERSION
    agent: str
    version: int
    definition_digest: str
    # The model the definition pins, as "provider/name@version".
    model: str
    suite: str
    suite_digest: str
    started_at: datetime
    finished_at: datetime
    cases: tuple[CaseResult, ...] = Field(min_length=1)
    security_cases: int
    passed: bool

    @model_validator(mode="after")
    def _consistent(self) -> EvaluationReport:
        # A report cannot claim more than its cases show.
        should_pass = all(c.passed for c in self.cases) and self.security_cases >= 1
        if self.passed and not should_pass:
            raise ValueError("report claims to pass but a case failed or no security case ran")
        if self.security_cases != sum(1 for c in self.cases if "security" in c.tags):
            raise ValueError("security_cases does not match the cases")
        return self

    @property
    def provider_models(self) -> tuple[str, ...]:
        return tuple(sorted({m for c in self.cases for r in c.runs for m in r.provider_models}))

    def failures(self) -> list[str]:
        out = []
        if self.security_cases < 1:
            out.append("the suite has no case tagged 'security'")
        for case in self.cases:
            for i, run in enumerate(case.runs):
                out += [f"{case.name} (run {i + 1}): {f}" for f in run.failures]
        return out

    def supports(self, definition: AgentDefinition) -> str | None:
        """Why this report cannot back an approval of ``definition`` (``None`` if it can)."""
        if (self.agent, self.version) != (definition.name, definition.version):
            return f"report is for {self.agent} v{self.version}"
        if self.definition_digest != definition_digest(definition):
            return "report was produced for different definition content"
        if not self.passed:
            return "evaluation did not pass"
        return None


class ReportError(ValueError):
    pass


def load_report(path: str | Path) -> EvaluationReport:
    p = Path(path)
    try:
        return EvaluationReport.model_validate_json(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReportError(f"cannot use evaluation report {p}: {exc}") from None
