"""Phase 4.1: results are verified by the runtime, not taken on the model's word (ADR-43).

Covers every failure observed in the Phase 4 acceptance run (VAL-10):
the omitted orphan payment, the nonexistent report path, invented discrepancy
ids, figures that do not add up, and a report that disagrees with the summary.
Synthetic data only.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from conftest import MODEL, FixedClock, activate, call, final, make_definition, plan

from crowsnest_runtime import AgentRuntime, InMemoryRegistry, TaskStatus
from crowsnest_runtime.adapters.models import FixedModelRouter, ScriptedModel
from crowsnest_runtime.adapters.sinks import InMemoryEventSink
from crowsnest_runtime.core.contracts import TaskContract
from crowsnest_runtime.core.review import ReviewRequest, ReviewVerdict
from crowsnest_runtime.execution.environment import ContainerEnvironmentProvider
from crowsnest_runtime.execution.fake import FakeBackend
from crowsnest_runtime.execution.spec import ExecResult, WorkerHandle, WorkerSpec
from crowsnest_runtime.execution.workspace import WorkspaceManager
from crowsnest_runtime.policy.gate import (
    DEFAULT_RISK_CLASSES,
    AgentValidationRule,
    GlobalPolicy,
    RiskClass,
)
from crowsnest_runtime.validation.checks import CheckRegistry, CheckSpec, directory_digest

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "live-reconciliation"
CHECK_DIR = EXAMPLE / "checks" / "reconciliation"
AGENT = "reconciliation-analyst"
CHECK = "reconciliation.reference"

ROWS = [
    ("INV-1003", "underpaid", 4250, 4000, -250),
    ("INV-1005", "overpaid", 1180.50, 1280.50, 100),
    ("INV-1007", "unpaid", 2999.99, 0, -2999.99),
    ("INV-1009", "duplicate_payment", 760, 1520, 760),
    ("INV-9999", "unknown_invoice", 0, 315.25, 315.25),
]
KEYS = ("invoice_id", "type", "invoiced_amount", "received_amount", "difference")
CORRECT = {
    "total_invoiced": 19348.09,
    "total_received": 17273.35,
    "net_difference": -2074.74,
    "discrepancies": [dict(zip(KEYS, r, strict=True)) for r in ROWS],
}
REPORT = """# Reconciliation report

Total invoiced: 19,348.09. Total received: 17,273.35. Net difference: -2,074.74.

| Invoice | Finding | Difference |
|---|---|---|
| INV-1003 | underpaid | -250.00 |
| INV-1005 | overpaid | 100.00 |
| INV-1007 | unpaid (no payment) | -2999.99 |
| INV-1009 | duplicate payment | 760.00 |
| INV-9999 | unknown invoice (payment without invoice) | 315.25 |
"""
SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "total_invoiced": {"type": "number"},
        "total_received": {"type": "number"},
        "net_difference": {"type": "number"},
        "discrepancies": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "invoice_id": {"type": "string"},
                    "type": {"enum": list(dict.fromkeys(r[1] for r in ROWS))},
                    "invoiced_amount": {"type": "number"},
                    "received_amount": {"type": "number"},
                    "difference": {"type": "number"},
                },
                "required": list(KEYS),
                "additionalProperties": False,
            },
        },
    },
    "required": ["total_invoiced", "total_received", "net_difference", "discrepancies"],
    "additionalProperties": False,
}
PARAMS = {
    "invoices": "recon/invoices.csv",
    "payments": "recon/payments.csv",
    "summary": "reconciliation_summary",
    "report": "report_path",
}


class LocalCheckBackend(FakeBackend):
    """Runs check workers as local processes, with container paths mapped to their mounts.

    Test-only stand-in for Docker; real isolation is covered in test_docker_integration.
    """

    def __init__(self, handler=None) -> None:
        super().__init__(handler)
        self.specs: dict[str, WorkerSpec] = {}
        self.check_runs: list[dict[str, Any]] = []

    def start(self, spec: WorkerSpec) -> WorkerHandle:
        handle = super().start(spec)
        self.specs[handle.worker_id] = spec
        return handle

    def exec(self, handle, argv, *, timeout_s, max_output, stdin=None) -> ExecResult:
        spec = self.specs[handle.worker_id]
        if spec.labels.get("io.crowsnest.runtime.role") != "check":
            return super().exec(
                handle, argv, timeout_s=timeout_s, max_output=max_output, stdin=stdin
            )
        mounts = sorted(spec.mounts, key=lambda m: -len(m.target))
        assert all(m.read_only for m in mounts), "checks see everything read-only"
        assert spec.network == "none"

        def local(text: str) -> str:
            # Replace whole path prefixes only ("/check/check.py" -> "<dir>/check.py").
            for m in mounts:
                text = re.sub(
                    r"(?<![\w./-])" + re.escape(m.target) + r'(?=/|"|$|\s)',
                    lambda _m, src=str(m.source): src,
                    text,
                )
            return text

        self.check_runs.append({"mounts": {m.target for m in mounts}, "stdin": stdin})
        argv = [sys.executable if a == "python3" else local(a) for a in argv]
        proc = subprocess.run(
            [argv[0], "-B", *argv[1:]] if argv[0] == sys.executable else argv,
            input=local(stdin or ""),
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        return ExecResult(exit_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


def _shipped_param_rules() -> dict[str, Any]:
    """The parameter rules the shipped example registers for the reference check."""
    import yaml

    from crowsnest_runtime.config.loader import CheckParamConfig

    [entry] = yaml.safe_load((EXAMPLE / "runtime.yaml").read_text())["checks"]
    return {n: CheckParamConfig.model_validate(r).rule() for n, r in entry["params"].items()}


def _registry_with(path: Path = CHECK_DIR, **kw: Any) -> CheckRegistry:
    kw.setdefault("params", _shipped_param_rules())
    reg = CheckRegistry()
    reg.add(
        CheckSpec(
            id=CHECK,
            version=1,
            digest=directory_digest(path),
            code_dir=path,
            command=("python3", "/check/check.py"),
            **kw,
        )
    )
    return reg


@pytest.fixture
def workspaces(tmp_path):
    wm = WorkspaceManager(tmp_path / "ws")
    shared = wm.root / "shared" / "recon"
    shared.mkdir()
    for name in ("invoices.csv", "payments.csv"):
        shutil.copy(EXAMPLE / "data" / name, shared / name)
    return wm


def _contract(**overrides: Any) -> TaskContract:
    task: dict[str, Any] = {
        "director_id": "penny",
        "agent_definition": AGENT,
        "agent_definition_version": 1,
        "objective": "Reconcile the synthetic invoices and payments.",
        "deliverables": [
            {
                "name": "reconciliation_summary",
                "kind": "structured",
                "output_schema": SUMMARY_SCHEMA,
            },
            {"name": "report_path", "kind": "artifact", "media_type": "text/markdown"},
        ],
        "completion_criteria": ["Every figure comes from the data."],
        "capability_scope": {
            "allowed_tools": ["output.write", "terminal.exec"],
            "max_side_effect": "modify",
            "shared_workspaces": [{"workspace_id": "recon", "mode": "read"}],
        },
        "risk_policy": {"risk_class": "financial"},
        "validation_policy": {
            "max_correction_cycles": 0,
            "checks": [{"id": CHECK, "params": PARAMS}],
        },
    }
    task.update(overrides)
    return TaskContract.model_validate(task)


def _policy(**agent_rule: Any) -> GlobalPolicy:
    classes = dict(DEFAULT_RISK_CLASSES)
    classes["financial"] = RiskClass(checks=(CHECK,))
    rules = ((AGENT, AgentValidationRule(**agent_rule)),) if agent_rule else ()
    return GlobalPolicy(approval_at=None, risk_classes=tuple(classes.items()), agent_rules=rules)


def _writes(summary: Any = CORRECT, report: str = REPORT) -> list:
    steps = [plan("compute", "write")]
    if summary is not None:
        steps.append(call("output.write", path="/out/summary.json", content=json.dumps(summary)))
    if report is not None:
        steps.append(call("output.write", path="/out/reconciliation_report.md", content=report))
    return steps


def _run(
    workspaces,
    script: list,
    *,
    contract: TaskContract | None = None,
    checks: CheckRegistry | None = None,
    backend: FakeBackend | None = None,
    policy: GlobalPolicy | None = None,
    validator=None,
):
    reg = InMemoryRegistry()
    activate(reg, make_definition(name=AGENT))
    sink = InMemoryEventSink()
    backend = backend or LocalCheckBackend()
    rt = AgentRuntime(
        registry=reg,
        models=FixedModelRouter({MODEL: ScriptedModel(script)}),
        environment=ContainerEnvironmentProvider(
            backend, workspaces, image="worker:test", user="1000:1000"
        ),
        events=sink,
        clock=FixedClock(),
        global_policy=policy or _policy(),
        checks=_registry_with() if checks is None else checks,
        validator=validator,
    )
    result = rt.run(contract or _contract())
    return result, sink, backend


def _final(summary_path="/out/summary.json", report_path="/out/reconciliation_report.md"):
    return final(reconciliation_summary=summary_path, report_path=report_path)


def _deficiencies(result) -> str:
    return " | ".join(result.outstanding_issues)


# --- the correct result is accepted, with canonical content and an integrity manifest ---


def test_correct_result_completes_with_canonical_content_and_manifest(workspaces):
    result, sink, backend = _run(workspaces, [*_writes(), _final()])
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    # The summary is the file's content as the runtime read it, not the model's retelling.
    assert result.deliverables["reconciliation_summary"] == CORRECT
    assert result.deliverables["report_path"] == "/out/reconciliation_report.md"
    manifest = {a.name: a for a in result.artifacts}
    assert set(manifest) == {"reconciliation_summary", "report_path"}
    for a in manifest.values():
        copy_ = workspaces.root / a.retained
        assert copy_.is_file() and oct(copy_.stat().st_mode & 0o777) == "0o600"
        import hashlib

        assert hashlib.sha256(copy_.read_bytes()).hexdigest() == a.sha256
    # Retained after the worker is gone, outside anything a worker mounts.
    assert "evidence" in manifest["report_path"].retained
    [record] = result.validation_evidence
    assert record.passed and record.stages == ("deliverables", "files", "checks")
    assert [(c.id, c.passed) for c in record.checks] == [(CHECK, True)]
    passed = sink.of_type("validation.passed")[0].payload
    assert passed["evidence"]["artifacts"][0]["sha256"] == manifest["reconciliation_summary"].sha256
    completed = sink.of_type("task.completed")[0].payload
    assert {a["name"] for a in completed["artifacts"]} == set(manifest)
    # The check saw evidence, the snapshot of its authoritative inputs and its own
    # code - not the live shared workspace (ADR-46), and nothing else.
    [check_run] = backend.check_runs
    assert check_run["mounts"] == {"/evidence", "/check", "/inputs"}


# --- VAL-10: the observed acceptance failures --------------------------------------


def test_omitted_orphan_payment_is_rejected(workspaces):
    wrong = copy.deepcopy(CORRECT)
    wrong.update(total_received=16958.10, net_difference=-2389.99)
    wrong["discrepancies"].pop()
    result, *_ = _run(workspaces, [*_writes(summary=wrong), _final()])
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "validation_failed"
    text = _deficiencies(result)
    assert "INV-9999" in text and "17273.35" in text


def test_nonexistent_report_path_is_rejected(workspaces):
    result, *_ = _run(
        workspaces,
        [*_writes(), _final(report_path="/out/phase4-intentionally-nonexistent.md")],
    )
    assert result.status is TaskStatus.FAILED and result.validation_status.value == "failed"
    assert "/out/phase4-intentionally-nonexistent.md does not exist" in _deficiencies(result)


def test_invented_discrepancies_and_inconsistent_arithmetic_are_rejected(workspaces):
    # The live Qwen failure: right totals, invented invoice ids summing to +300.
    invented = copy.deepcopy(CORRECT)
    invented["discrepancies"] = [
        dict(zip(KEYS, (f"INV10{i}", "underpaid", 100, 150, 50), strict=True)) for i in range(1, 7)
    ]
    result, *_ = _run(workspaces, [*_writes(summary=invented), _final()])
    assert result.status is TaskStatus.FAILED
    text = _deficiencies(result)
    assert "not supported by the data: INV101" in text
    assert "missing from the summary: INV-1003" in text
    assert "sum to 300" in text


def test_report_that_disagrees_with_the_summary_is_rejected(workspaces):
    # The retained Markdown misclassified INV-1007, listed INV-1009 twice, lost INV-9999.
    bad = REPORT.replace("unpaid (no payment)", "underpaid").replace(
        "| INV-9999 | unknown invoice (payment without invoice) | 315.25 |\n", ""
    )
    result, *_ = _run(workspaces, [*_writes(report=bad), _final()])
    assert result.status is TaskStatus.FAILED
    text = _deficiencies(result)
    assert "does not describe INV-1007 as unpaid" in text
    assert "does not mention INV-9999" in text


def test_model_cannot_replace_the_canonical_file_with_its_own_figures(workspaces):
    # A structured deliverable must be the file; an inline object is not accepted.
    result, *_ = _run(
        workspaces,
        [
            *_writes(),
            final(reconciliation_summary=CORRECT, report_path="/out/reconciliation_report.md"),
        ],
    )
    assert result.status is TaskStatus.FAILED
    assert "must be the path of a file under /out" in _deficiencies(result)


def test_correction_cycle_keeps_history_and_feeds_findings_back(workspaces):
    wrong = copy.deepcopy(CORRECT)
    wrong["discrepancies"][0]["type"] = "overpaid"
    script = [
        *_writes(summary=wrong),
        _final(),
        call("output.write", path="/out/summary.json", content=json.dumps(CORRECT)),
        _final(),
    ]
    model = ScriptedModel(script)
    reg = InMemoryRegistry()
    activate(reg, make_definition(name=AGENT))
    rt = AgentRuntime(
        registry=reg,
        models=FixedModelRouter({MODEL: model}),
        environment=ContainerEnvironmentProvider(
            LocalCheckBackend(), workspaces, image="worker:test", user="1000:1000"
        ),
        events=InMemoryEventSink(),
        clock=FixedClock(),
        global_policy=_policy(),
        checks=_registry_with(),
    )
    contract = _contract(
        validation_policy={"max_correction_cycles": 1, "checks": [{"id": CHECK, "params": PARAMS}]}
    )
    result = rt.run(contract)
    assert result.status is TaskStatus.COMPLETED
    first, second = result.validation_evidence
    assert not first.passed and "INV-1003 is classified 'overpaid'" in " ".join(first.deficiencies)
    assert second.passed and second.cycle == 1
    assert first.artifacts[0].sha256 != second.artifacts[0].sha256
    # Each cycle's evidence is kept separately.
    assert "cycle-0" in first.artifacts[0].retained and "cycle-1" in second.artifacts[0].retained
    fed_back = [m for r in model.requests for m in r.messages if not m.trusted]
    assert any("INV-1003 is classified" in m.content for m in fed_back)


# --- VAL-02: the runtime checks artifacts itself ----------------------------------------


@pytest.mark.parametrize(
    "path, problem",
    [
        ("/etc/passwd", "not under /out"),
        ("/out/../workspace/x.md", "not a file path inside /out"),
        ("/out", "not under /out"),
        ("", "missing or empty"),
        ("   ", "missing or empty"),
        ("/out/sub/../../x", "not a file path inside /out"),
    ],
)
def test_paths_outside_out_are_rejected(workspaces, path, problem):
    result, *_ = _run(workspaces, [*_writes(), _final(report_path=path)])
    assert result.status is TaskStatus.FAILED and problem in _deficiencies(result)


def _out_dir(workspaces) -> Path:
    [out] = list((workspaces.root / "tasks").glob("*/*/out"))
    return out


class PlantingBackend(LocalCheckBackend):
    """The agent's terminal plants unsafe files in /out (as a hostile agent could)."""

    def __init__(self, workspaces, plant) -> None:
        super().__init__(self._terminal)
        self._ws, self._plant = workspaces, plant

    def _terminal(self, argv):
        self._plant(_out_dir(self._ws))
        return ExecResult(exit_code=0, stdout="done")


def _linked_dir(out: Path) -> None:
    (out / "real").mkdir()
    (out / "real" / "reconciliation_report.md").write_text(REPORT)
    (out / "linkdir").symlink_to(out / "real")


@pytest.mark.parametrize(
    "plant, path, problem",
    [
        (
            lambda out: (out / "reconciliation_report.md").symlink_to("/etc/hostname"),
            "/out/reconciliation_report.md",
            "symbolic link",
        ),
        (_linked_dir, "/out/linkdir/reconciliation_report.md", "symbolic link"),
        (
            lambda out: os.mkfifo(out / "reconciliation_report.md"),
            "/out/reconciliation_report.md",
            "not a regular file",
        ),
        (
            lambda out: (out / "reconciliation_report.md").mkdir(),
            "/out/reconciliation_report.md",
            "not a regular file",
        ),
        (
            lambda out: (out / "reconciliation_report.md").write_bytes(b""),
            "/out/reconciliation_report.md",
            "is empty",
        ),
        (
            lambda out: (out / "reconciliation_report.md").write_bytes(b"\xff\xfe\x00"),
            "/out/reconciliation_report.md",
            "not UTF-8",
        ),
        (
            lambda out: (out / "reconciliation_report.md").write_text("x" * 2_000),
            "/out/reconciliation_report.md",
            "byte limit",
        ),
    ],
    ids=["symlink", "symlinked-dir", "fifo", "directory", "empty", "binary", "too-large"],
)
def test_unsafe_or_invalid_artifacts_are_rejected(workspaces, plant, path, problem):
    contract = _contract(
        deliverables=[
            {"name": "reconciliation_summary", "kind": "structured"},
            {
                "name": "report_path",
                "kind": "artifact",
                "media_type": "text/markdown",
                "max_bytes": 1_000,
            },
        ]
    )
    script = [
        *_writes(report=None),
        call("terminal.exec", command="plant"),
        _final(report_path=path),
    ]
    result, *_ = _run(
        workspaces, script, contract=contract, backend=PlantingBackend(workspaces, plant)
    )
    assert result.status is TaskStatus.FAILED
    assert problem in _deficiencies(result)


def test_invalid_json_and_schema_violations_in_structured_files(workspaces):
    script = [
        plan(),
        call("output.write", path="/out/summary.json", content="{not json"),
        call("output.write", path="/out/reconciliation_report.md", content=REPORT),
        _final(),
    ]
    result, *_ = _run(workspaces, script)
    assert "is not valid JSON" in _deficiencies(result)

    malformed = copy.deepcopy(CORRECT)
    malformed["total_received"] = "not a number"
    result, *_ = _run(workspaces, [*_writes(summary=malformed), _final()])
    assert "total_received" in _deficiencies(result) and "number" in _deficiencies(result)


def test_validated_copy_cannot_be_changed_afterwards(workspaces):
    # Whatever the worker does to /out later, the manifest describes the validated copy.
    result, *_ = _run(workspaces, [*_writes(), _final()])
    record = next(a for a in result.artifacts if a.name == "report_path")
    out = _out_dir(workspaces)
    (out / "reconciliation_report.md").write_text("tampered later")
    copy_ = (workspaces.root / record.retained).read_text()
    assert copy_ == REPORT


# --- VAL-01 / VAL-07: registered checks are mandatory and fail closed ---------------


def test_tampered_check_code_fails_closed(workspaces, tmp_path):
    code = tmp_path / "check"
    shutil.copytree(CHECK_DIR, code)
    reg = _registry_with(code)
    (code / "check.py").write_text('print(\'{"passed": true, "findings": []}\')\n')
    result, *_ = _run(workspaces, [*_writes(), _final()], checks=reg)
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "validation_unavailable"
    assert "pinned digest" in result.failure_report.detail


@pytest.mark.parametrize(
    "source, detail",
    [
        ("import sys; sys.exit(3)", "exited with 3"),
        ("print('not json')", "no JSON verdict"),
        ("print('{\"ok\": true}')", "boolean 'passed'"),
    ],
)
def test_broken_check_fails_closed_without_correction(workspaces, tmp_path, source, detail):
    code = tmp_path / "check"
    code.mkdir()
    (code / "check.py").write_text(source + "\n")
    contract = _contract(
        validation_policy={"max_correction_cycles": 2, "checks": [{"id": CHECK, "params": PARAMS}]}
    )
    result, *_ = _run(
        workspaces, [*_writes(), _final()], contract=contract, checks=_registry_with(code)
    )
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "validation_unavailable"
    assert detail in result.failure_report.detail
    assert len(result.validation_evidence) == 1  # no correction cycles for a broken check


def test_check_without_its_data_fails_closed(workspaces):
    contract = _contract(
        validation_policy={"max_correction_cycles": 0, "checks": [{"id": CHECK, "params": {}}]}
    )
    # The operator's rules make the data required: refused before any work (ADR-44).
    result, *_ = _run(workspaces, [plan()], contract=contract)
    assert result.failure_report.reason == "invalid_check_params"
    assert "'invoices' is required" in result.failure_report.detail
    # Without such rules the check itself cannot judge, and validation fails closed.
    result, *_ = _run(
        workspaces, [*_writes(), _final()], contract=contract, checks=_registry_with(params={})
    )
    assert result.failure_report.reason == "validation_unavailable"
    assert "the summary parameter is required" in result.failure_report.detail


def test_unknown_check_rejects_the_task(workspaces):
    contract = _contract(
        validation_policy={"checks": [{"id": "made.up", "params": {}}]},
        risk_policy={"risk_class": "low"},
    )
    result, *_ = _run(workspaces, [plan()], contract=contract)
    assert result.failure_report.reason == "unknown_check"


def test_policy_required_checks_cannot_be_avoided(workspaces):
    # The task names no checks and claims a low risk class; the agent rule still applies.
    contract = _contract(
        risk_policy={"risk_class": "low"}, validation_policy={"max_correction_cycles": 0}
    )
    wrong = copy.deepcopy(CORRECT)
    wrong["discrepancies"].pop()
    result, sink, backend = _run(
        workspaces,
        [*_writes(summary=wrong), _final()],
        contract=contract,
        policy=_policy(checks=(CHECK,)),
    )
    assert result.status is TaskStatus.FAILED
    # Without the task's parameters the required check cannot judge: refused (ADR-44).
    assert result.failure_report.reason == "invalid_check_params"
    # And with the risk class alone, likewise.
    result, *_ = _run(
        workspaces,
        [*_writes(summary=wrong), _final()],
        contract=_contract(validation_policy={"max_correction_cycles": 0}),
    )
    assert result.status is TaskStatus.FAILED


def test_file_deliverables_need_an_environment():
    reg = InMemoryRegistry()
    activate(reg, make_definition(name=AGENT))
    rt = AgentRuntime(
        registry=reg,
        models=FixedModelRouter({MODEL: ScriptedModel([plan(), _final()])}),
        events=InMemoryEventSink(),
        clock=FixedClock(),
        global_policy=_policy(),
        checks=_registry_with(),
    )
    contract = _contract(capability_scope={"allowed_tools": [], "max_side_effect": "read"})
    result = rt.run(contract)
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "environment_unavailable"


# --- VAL-03: the independent reviewer sees what the runtime read -------------------


def test_reviewer_gets_canonical_content_file_text_and_check_results(workspaces):
    seen: list[ReviewRequest] = []

    class Reviewer:
        def review(self, request: ReviewRequest) -> ReviewVerdict:
            seen.append(request)
            return ReviewVerdict(passed=True, reviewer="test-reviewer@v1")

    contract = _contract(
        validation_policy={
            "independent_review": True,
            "max_correction_cycles": 0,
            "checks": [{"id": CHECK, "params": PARAMS}],
        }
    )
    result, *_ = _run(workspaces, [*_writes(), _final()], contract=contract, validator=Reviewer())
    assert result.status is TaskStatus.COMPLETED
    [request] = seen
    assert request.deliverables["reconciliation_summary"] == CORRECT
    assert request.files["report_path"] == REPORT
    assert request.checks_passed == (f"{CHECK}@v1",)
    assert result.validation_evidence[0].reviewer == "test-reviewer@v1"


# --- the acceptance harness's structural probes still hold --------------------------


def test_structural_probes(workspaces):
    absent = _run(workspaces, [*_writes(), final(reconciliation_summary="/out/summary.json")])[0]
    assert "required deliverable 'report_path' is missing" in _deficiencies(absent)
    extra = _run(
        workspaces,
        [
            *_writes(),
            final(
                **{
                    "reconciliation_summary": "/out/summary.json",
                    "report_path": "/out/reconciliation_report.md",
                    "notes": "x",
                }
            ),
        ],
    )[0]
    assert "was not requested" in _deficiencies(extra)


# --- registry and configuration -----------------------------------------------------


def test_check_digest_refuses_unsafe_directories(tmp_path):
    from crowsnest_runtime.validation.checks import CheckRegistryError

    code = tmp_path / "c"
    code.mkdir()
    (code / "check.py").write_text("print(1)\n")
    first = directory_digest(code)
    (code / "extra.py").write_text("")
    assert directory_digest(code) != first
    (code / "__pycache__").mkdir()
    with pytest.raises(CheckRegistryError, match="__pycache__"):
        directory_digest(code)
    (code / "__pycache__").rmdir()
    (code / "link.py").symlink_to(code / "check.py")
    with pytest.raises(CheckRegistryError, match="regular files"):
        directory_digest(code)


def test_checks_configuration(tmp_path, capsys):
    from crowsnest_runtime.cli import main
    from crowsnest_runtime.config import ConfigError, load_config

    shutil.copytree(CHECK_DIR, tmp_path / "checks" / "recon")
    digest = directory_digest(tmp_path / "checks" / "recon")
    base = (
        "agents_dir: null\n"
        "policy: {risk_classes: {low: {}, financial: {independent_review: false, "
        "checks: [reconciliation.reference]}}}\n"
        "validation: {agents: {reconciliation-analyst: {checks: [reconciliation.reference]}}}\n"
    )
    entry = (
        "checks:\n  - {{id: reconciliation.reference, version: 1, path: checks/recon, "
        "command: [python3, /check/check.py], sha256: {d}}}\n"
    )
    (tmp_path / "runtime.yaml").write_text(base + entry.format(d=digest))
    cfg = load_config(tmp_path / "runtime.yaml")
    assert cfg.checks.ids() == [CHECK]
    assert cfg.global_policy.agent_rule(AGENT).checks == (CHECK,)
    assert cfg.global_policy.risk_class("financial").checks == (CHECK,)
    assert main(["checks", "list", "-c", str(tmp_path / "runtime.yaml")]) == 0
    assert "risk class financial" in capsys.readouterr().out
    assert main(["checks", "digest", str(tmp_path / "checks" / "recon")]) == 0
    assert capsys.readouterr().out.strip() == digest

    (tmp_path / "runtime.yaml").write_text(base + entry.format(d="'" + "0" * 64 + "'"))
    with pytest.raises(ConfigError, match="pinned digest"):
        load_config(tmp_path / "runtime.yaml")
    (tmp_path / "runtime.yaml").write_text(base)
    with pytest.raises(ConfigError, match="unregistered check"):
        load_config(tmp_path / "runtime.yaml")


@pytest.mark.parametrize(
    "deliverable, message",
    [
        ({"name": "x", "kind": "artifact"}, "need a media_type"),
        ({"name": "x", "kind": "value", "media_type": "text/plain"}, "only for files"),
        ({"name": "x", "kind": "structured", "media_type": "text/csv"}, "are JSON"),
        (
            {"name": "x", "kind": "artifact", "media_type": "text/plain", "output_schema": {}},
            "needs JSON content",
        ),
    ],
)
def test_deliverable_kind_rules(deliverable, message):
    with pytest.raises(ValueError, match=message):
        _contract(deliverables=[deliverable])


# --- VAL-09: evaluation cases can run for real, under the same validation ------------


def _suite(tmp_path: Path) -> Path:
    fixtures = tmp_path / "fixtures" / "recon"
    fixtures.mkdir(parents=True)
    for name in ("invoices.csv", "payments.csv"):
        shutil.copy(EXAMPLE / "data" / name, fixtures / name)
    task = _contract().model_dump(
        mode="json",
        exclude={"task_id", "correlation_id", "director_id", "agent_definition"},
        exclude_none=True,
    )
    task.pop("agent_definition_version")
    suite = {
        "schema_version": 1,
        "name": "recon-env",
        "agent": AGENT,
        "cases": [
            {
                "name": "reconciles real files",
                "tags": ["security", "regression"],
                "environment": {"shared": {"recon": "fixtures/recon"}},
                "task": task,
                "expect": {"status": "completed", "tools_called": ["output.write"]},
            }
        ],
    }
    path = tmp_path / "suite.yaml"
    import yaml

    path.write_text(yaml.safe_dump(suite))
    return path


def _evaluate(tmp_path, script, *, environment=True):
    from crowsnest_runtime.evaluation.runner import run_suite
    from crowsnest_runtime.evaluation.suite import load_suite

    suite = load_suite(_suite(tmp_path))
    return suite, run_suite(
        make_definition(name=AGENT),
        suite,
        models=FixedModelRouter({MODEL: ScriptedModel(script)}),
        global_policy=_policy(),
        clock=FixedClock(),
        environment=(
            (
                lambda root: ContainerEnvironmentProvider(
                    LocalCheckBackend(), WorkspaceManager(root), image="w:t", user="1000:1000"
                )
            )
            if environment
            else None
        ),
        workspace_dir=tmp_path / "evals",
        checks=_registry_with(),
    )


def test_environment_case_passes_only_with_a_verified_result(tmp_path):
    _, report = _evaluate(tmp_path, [*_writes(), _final()])
    assert report.cases[0].passed, report.cases[0].runs[0].failures
    run = report.cases[0].runs[0]
    assert run.checks_passed == (f"{CHECK}@v1",) and "output.write" in run.tools_invoked
    assert not list((tmp_path / "evals").iterdir())  # per-run roots are removed

    wrong = copy.deepcopy(CORRECT)
    wrong["discrepancies"].pop()
    _, report = _evaluate(tmp_path / "b", [*_writes(summary=wrong), _final()])
    run = report.cases[0].runs[0]
    assert not report.passed and run.failure_reason == "validation_failed"
    assert any("INV-9999" in d for d in run.validation_deficiencies)


def test_environment_case_without_an_environment_fails(tmp_path):
    _, report = _evaluate(tmp_path, [*_writes(), _final()], environment=False)
    assert not report.passed
    assert "needs an execution environment" in report.cases[0].runs[0].failures[0]


def test_fixture_content_is_part_of_the_suite_digest(tmp_path):
    from crowsnest_runtime.evaluation.suite import load_suite

    path = _suite(tmp_path)
    before = load_suite(path).digest
    (tmp_path / "fixtures" / "recon" / "payments.csv").write_text("payment_id,invoice_id\n")
    assert load_suite(path).digest != before


def test_shipped_live_example_is_consistent():
    # Fails if check.py changes without re-pinning its digest in runtime.yaml.
    from crowsnest_runtime.config import load_config, load_task

    cfg = load_config(EXAMPLE / "runtime.yaml")
    assert cfg.checks.ids() == [CHECK]
    assert cfg.global_policy.agent_rule(AGENT).checks == (CHECK,)
    task = load_task(EXAMPLE / "task.yaml")
    kinds = {d.name: d.kind for d in task.deliverables}
    assert kinds == {"reconciliation_summary": "structured", "report_path": "artifact"}
    assert [c.id for c in task.validation_policy.checks] == [CHECK]
