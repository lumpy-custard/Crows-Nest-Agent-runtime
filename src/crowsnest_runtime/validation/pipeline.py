"""The validation pipeline for a candidate result (ADR-08, ADR-43).

Stages, in order; a stage runs only when every earlier one passed:

1. ``deliverables``: required deliverables present, nothing undeclared, values
   match their schemas.
2. ``files``: file deliverables are read by the runtime itself (exists, regular,
   no links, inside ``/out``, within size), checked against their media type and
   schema, hashed and copied aside. Structured deliverables become their parsed
   content: the canonical result.
3. ``checks``: registered deterministic validators, in isolated workers.

Independent (model) review runs after this pipeline, in the loop. Deficiencies
are correctable by the agent; a check that cannot give a verdict is not, and
fails validation closed (``malfunction``).
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, field
from typing import Any

from ..core import schema
from ..core.contracts import ArtifactRecord, CheckOutcome, CoveredDeliverable, TaskContract
from ..core.ports import CheckUnavailable, FileRejected, ValidationEnvironment
from .checks import CheckSpec, run_check
from .deterministic import check_deliverables

REVIEW_TEXT_CHARS = 50_000


@dataclass
class PipelineResult:
    passed: bool
    stages: list[str] = field(default_factory=list)
    deficiencies: list[str] = field(default_factory=list)
    deliverables: dict[str, Any] = field(default_factory=dict)
    artifacts: list[ArtifactRecord] = field(default_factory=list)
    checks: list[CheckOutcome] = field(default_factory=list)
    malfunction: str | None = None
    # Text of captured artifacts (bounded), for the independent reviewer.
    texts: dict[str, str] = field(default_factory=dict)


def _content_problem(media_type: str, content: bytes) -> tuple[str | None, Any]:
    """(problem, parsed JSON or None) for a captured file of ``media_type``."""
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return "is not UTF-8 text", None
    if not text.strip():
        return "has no content", None
    if media_type == "application/json":
        try:
            return None, json.loads(text)
        except ValueError as exc:
            return f"is not valid JSON ({exc})", None
    if media_type == "text/csv":
        try:
            rows = list(csv.reader(io.StringIO(text)))
        except csv.Error as exc:
            return f"is not valid CSV ({exc})", None
        if not rows or not any(cell.strip() for cell in rows[0]):
            return "has no CSV header row", None
        widths = {len(r) for r in rows if r}
        if len(widths) > 1:
            return "has CSV rows of differing widths", None
    return None, None


def validate_candidate(
    contract: TaskContract,
    deliverables: dict[str, Any],
    *,
    env: ValidationEnvironment | None,
    checks: list[tuple[CheckSpec, dict[str, Any]]],
    cycle: int,
    inputs: Any = None,  # the task's InputEvidence (ADR-46)
) -> PipelineResult:
    out = PipelineResult(passed=False)

    # 1. Presence, undeclared names and value schemas.
    out.stages.append("deliverables")
    report = check_deliverables(contract, deliverables)
    out.deficiencies.extend(report.deficiencies)
    if out.deficiencies:
        return out
    canonical = dict(deliverables)
    for_checks: dict[str, Any] = {}
    declared = {d.name: d for d in contract.deliverables}

    # 2. Files: read by the runtime, never taken on the model's word.
    files = [d for d in contract.deliverables if d.is_file and d.name in deliverables]
    if files:
        out.stages.append("files")
    for spec in files:
        if env is None:
            out.malfunction = "file deliverables need an execution environment"
            return out
        media = spec.media_type or "application/json"
        try:
            captured = env.capture(
                spec.name, deliverables[spec.name], max_bytes=spec.max_bytes, cycle=cycle
            )
        except FileRejected as exc:
            out.deficiencies.append(f"deliverable '{spec.name}': {exc}")
            continue
        problem, parsed = _content_problem(media, captured.content)
        if problem:
            out.deficiencies.append(f"deliverable '{spec.name}': {captured.path} {problem}")
            continue
        if spec.output_schema is not None:
            for p in schema.validate(parsed, spec.output_schema, spec.name):
                out.deficiencies.append(f"deliverable {p} (in {captured.path})")
        out.artifacts.append(
            ArtifactRecord(
                name=spec.name,
                path=captured.path,
                retained=captured.retained,
                sha256=captured.sha256,
                bytes=captured.size,
                media_type=media,
            )
        )
        entry: dict[str, Any] = {
            "kind": spec.kind,
            "media_type": media,
            "file": captured.check_path,
            "sha256": captured.sha256,
        }
        if spec.kind == "artifact":
            out.texts[spec.name] = captured.content.decode("utf-8")[:REVIEW_TEXT_CHARS]
        if spec.kind == "structured":
            canonical[spec.name] = parsed  # the file's content is the result
            entry["value"] = parsed
        else:
            canonical[spec.name] = captured.path
        for_checks[spec.name] = entry
    if out.deficiencies:
        return out
    for name, value in canonical.items():
        if name in declared and not declared[name].is_file:
            for_checks[name] = {"kind": "value", "value": value}
    out.deliverables = canonical

    # 3. Registered checks, in isolated workers.
    if checks:
        out.stages.append("checks")
        if env is None:
            out.malfunction = "checks need an execution environment"
            return out
        shared = [g.workspace_id for g in contract.capability_scope.shared_workspaces]
        for spec, params in checks:
            try:
                verdict = run_check(
                    env,
                    spec,
                    task_id=str(contract.task_id),
                    params=params,
                    deliverables=for_checks,
                    shared=shared,
                    cycle=cycle,
                    inputs=inputs,
                )
            except CheckUnavailable as exc:
                out.malfunction = str(exc)
                return out
            out.checks.append(
                CheckOutcome(
                    id=spec.id,
                    version=spec.version,
                    digest=spec.digest,
                    passed=verdict.passed,
                    findings=verdict.findings,
                    params=params,
                    covered=tuple(
                        CoveredDeliverable(deliverable=n, sha256=h)
                        for n, h in sorted(verdict.checked.items())
                    ),
                )
            )
            if not verdict.passed:
                out.deficiencies.extend(f"check {spec.id}: {f}" for f in verdict.findings)
    out.passed = not out.deficiencies
    return out
