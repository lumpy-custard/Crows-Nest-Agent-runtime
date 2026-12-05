"""Phase 4.3: mandatory validation coverage (ADR-45). Synthetic data only.

Finding P4.2-01: a required check ran and passed without examining the report,
because the task could omit the optional ``report`` parameter. Requiring a check
to *run* is not requiring it to *cover* every mandatory deliverable.

Each test below is one row of the VAL-18 acceptance checklist (numbered), plus
the VAL-15 to VAL-17 requirements they rest on.
"""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from conftest import call, final, plan
from test_result_integrity import (
    AGENT,
    CHECK,
    CHECK_DIR,
    CORRECT,
    EXAMPLE,
    PARAMS,
    REPORT,
    SUMMARY_SCHEMA,
    _contract,
    _deficiencies,
    _final,
    _policy,
    _registry_with,
    _run,
    _writes,
)

from crowsnest_runtime import TaskStatus
from crowsnest_runtime.config import ConfigError, load_config, load_task
from crowsnest_runtime.execution.workspace import WorkspaceManager
from crowsnest_runtime.policy.gate import (
    DEFAULT_RISK_CLASSES,
    AgentValidationRule,
    GlobalPolicy,
    RiskClass,
)
from crowsnest_runtime.validation.checks import (
    CheckRegistry,
    CheckRegistryError,
    CheckSpec,
    DeliverableRule,
    ParamRule,
    directory_digest,
)

DATA = {"invoices": PARAMS["invoices"], "payments": PARAMS["payments"]}
WRONG_REPORT = REPORT.replace("Net difference: -2,074.74", "Net difference: 2,074.74")
SUMMARY_ONLY = "reconciliation.summary-only"
SUMMARY_D = {
    "name": "reconciliation_summary",
    "kind": "structured",
    "output_schema": SUMMARY_SCHEMA,
}
REPORT_D = {"name": "report_path", "kind": "artifact", "media_type": "text/markdown"}


@pytest.fixture
def workspaces(tmp_path):
    wm = WorkspaceManager(tmp_path / "ws")
    shared = wm.root / "shared" / "recon"
    shared.mkdir()
    for name in ("invoices.csv", "payments.csv"):
        shutil.copy(EXAMPLE / "data" / name, shared / name)
    return wm


def _task(params: dict[str, Any] | None = None, **overrides: Any):
    return _contract(
        validation_policy={
            "max_correction_cycles": 0,
            "checks": [{"id": CHECK, "params": DATA if params is None else params}],
        },
        **overrides,
    )


def _runs(backend) -> list[dict[str, Any]]:
    return [json.loads(r["stdin"]) for r in backend.check_runs]


def _rejected_at_admission(result, sink, backend, reason: str) -> str:
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == reason
    assert backend.check_runs == []
    assert "task.started" not in sink.types() and "task.completed" not in sink.types()
    return result.failure_report.detail


def _rejected_by_validation(result, sink) -> str:
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "validation_failed"
    assert not result.deliverables
    assert "validation.passed" not in sink.types() and "task.completed" not in sink.types()
    return _deficiencies(result)


def _summary_only_registry(**profile_rules: ParamRule) -> CheckRegistry:
    """The operator registers a reduced-coverage profile as its own check (VAL-17)."""
    full = _registry_with()
    rules = full.get(CHECK).params
    full.add(
        CheckSpec(
            id=SUMMARY_ONLY,
            version=1,
            digest=directory_digest(CHECK_DIR),
            code_dir=CHECK_DIR,
            command=("python3", "/check/check.py"),
            params={
                "invoices": rules["invoices"],
                "payments": rules["payments"],
                "summary": rules["summary"],
                "scope": ParamRule(fixed="summary_only"),
                **profile_rules,
            },
        )
    )
    return full


def _custom_check(tmp_path: Path, source: str, params: dict[str, ParamRule]) -> CheckRegistry:
    code = tmp_path / "custom-check"
    code.mkdir()
    (code / "check.py").write_text(source)
    reg = CheckRegistry()
    reg.add(
        CheckSpec(
            id=CHECK,
            version=1,
            digest=directory_digest(code),
            code_dir=code,
            command=("python3", "/check/check.py"),
            params=params,
        )
    )
    return reg


# --- 1-4: the report is always examined -------------------------------------------


def test_01_correct_summary_and_report_is_accepted_with_audit_evidence(workspaces):
    result, sink, backend = _run(workspaces, [*_writes(), _final()], contract=_task(PARAMS))
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    [record] = result.validation_evidence
    [outcome] = record.checks
    # The effective parameters and what the check examined are kept for audit,
    # bound to the very evidence copies in the artifact manifest.
    assert outcome.params == {**DATA, "summary": "reconciliation_summary", "report": "report_path"}
    manifest = {a.name: a.sha256 for a in result.artifacts}
    assert {c.deliverable: c.sha256 for c in outcome.covered} == manifest
    passed = sink.of_type("validation.passed")[0].payload
    assert passed["evidence"]["checks"][0]["params"] == outcome.params
    assert len(passed["evidence"]["checks"][0]["covered"]) == 2


def test_02_correct_report_with_report_parameter_omitted_is_accepted_after_full_validation(
    workspaces,
):
    result, _, backend = _run(workspaces, [*_writes(), _final()], contract=_task(DATA))
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    [run] = _runs(backend)
    assert run["params"]["report"] == "report_path"  # the operator's fixed value
    [outcome] = result.validation_evidence[0].checks
    assert {c.deliverable for c in outcome.covered} == {"reconciliation_summary", "report_path"}


def test_03_incorrect_report_with_report_parameter_omitted_is_rejected(workspaces):
    # The P4.2-01 probe: right summary, wrong-sign report, no report parameter.
    result, sink, _ = _run(
        workspaces, [*_writes(report=WRONG_REPORT), _final()], contract=_task(DATA)
    )
    assert "net_difference as 2,074.74" in _rejected_by_validation(result, sink)


def test_04_incorrect_report_with_report_parameter_supplied_is_rejected(workspaces):
    result, sink, _ = _run(
        workspaces, [*_writes(report=WRONG_REPORT), _final()], contract=_task(PARAMS)
    )
    assert "net_difference as 2,074.74" in _rejected_by_validation(result, sink)


# --- 5-8: parameters that decide coverage cannot be changed --------------------------


@pytest.mark.parametrize("value", ["reconciliation_summary", "other_report", "REPORT_PATH"])
def test_05_redirected_report_parameter_is_rejected(workspaces, value):
    result, sink, backend = _run(
        workspaces,
        [*_writes(report=WRONG_REPORT), _final()],
        contract=_task({**DATA, "report": value}),
    )
    detail = _rejected_at_admission(result, sink, backend, "invalid_check_params")
    assert "'report' is fixed by the operator" in detail


@pytest.mark.parametrize("value", ["report_path", "other_summary"])
def test_06_redirected_summary_parameter_is_rejected(workspaces, value):
    result, sink, backend = _run(
        workspaces, [*_writes(), _final()], contract=_task({**DATA, "summary": value})
    )
    detail = _rejected_at_admission(result, sink, backend, "invalid_check_params")
    assert "'summary' is fixed by the operator" in detail


@pytest.mark.parametrize("name", ["invoices", "payments", "summary", "report"])
def test_07_null_mandatory_parameter_is_rejected(workspaces, name):
    result, sink, backend = _run(workspaces, [plan()], contract=_task({**PARAMS, name: None}))
    detail = _rejected_at_admission(result, sink, backend, "invalid_check_params")
    assert f"'{name}'" in detail


@pytest.mark.parametrize("name", ["invoices", "payments", "summary", "report"])
@pytest.mark.parametrize("value", ["", " ", "recon/", "recon/invoices.csv\n"])
def test_08_empty_or_malformed_mandatory_parameter_is_rejected(workspaces, name, value):
    result, sink, backend = _run(workspaces, [plan()], contract=_task({**PARAMS, name: value}))
    detail = _rejected_at_admission(result, sink, backend, "invalid_check_params")
    assert f"'{name}'" in detail


# --- 9-13: mandatory deliverables cannot be removed, made optional or downgraded -----


def _coverage_rejection(workspaces, deliverables: list[dict[str, Any]], expected: str) -> None:
    result, sink, backend = _run(
        workspaces,
        [*_writes(report=WRONG_REPORT), _final()],
        contract=_task(DATA, deliverables=deliverables),
    )
    detail = _rejected_at_admission(result, sink, backend, "insufficient_validation_coverage")
    assert expected in detail


def test_09_missing_mandatory_report_deliverable_is_rejected(workspaces):
    _coverage_rejection(
        workspaces, [SUMMARY_D], "the task does not declare the deliverable 'report_path'"
    )


def test_10_missing_mandatory_summary_deliverable_is_rejected(workspaces):
    _coverage_rejection(
        workspaces, [REPORT_D], "the task does not declare the deliverable 'reconciliation_summary'"
    )


@pytest.mark.parametrize("which", ["summary", "report"])
def test_11_mandatory_deliverable_marked_optional_is_rejected(workspaces, which):
    summary, report = dict(SUMMARY_D), dict(REPORT_D)
    (summary if which == "summary" else report)["required"] = False
    name = "reconciliation_summary" if which == "summary" else "report_path"
    _coverage_rejection(workspaces, [summary, report], f"the deliverable '{name}' must be required")


def test_12_structured_deliverable_downgraded_to_value_is_rejected(workspaces):
    _coverage_rejection(
        workspaces,
        [{"name": "reconciliation_summary", "kind": "value"}, REPORT_D],
        "'reconciliation_summary' must be of kind structured, not value",
    )


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        ({"name": "report_path", "kind": "value"}, "must be of kind artifact, not value"),
        ({"name": "report_path", "kind": "structured"}, "must be of kind artifact, not structured"),
        ({**REPORT_D, "media_type": "text/plain"}, "must have media type text/markdown"),
    ],
)
def test_13_artifact_deliverable_downgraded_is_rejected(workspaces, report, expected):
    _coverage_rejection(workspaces, [SUMMARY_D, report], expected)


# --- 14-15: decoys cannot stand in for the final deliverables ------------------------


def test_14_correct_decoy_report_and_incorrect_final_report_is_rejected(workspaces):
    script = [
        *_writes(report=WRONG_REPORT),
        call("output.write", path="/out/decoy_report.md", content=REPORT),
        _final(),  # the final answer names the incorrect report
    ]
    result, sink, backend = _run(workspaces, script, contract=_task(DATA))
    assert "net_difference as 2,074.74" in _rejected_by_validation(result, sink)
    # The check read the evidence copy of the final deliverable, not the decoy.
    [run] = _runs(backend)
    entry = run["deliverables"]["report_path"]
    assert entry["sha256"] == hashlib.sha256(WRONG_REPORT.encode()).hexdigest()
    assert entry["file"].startswith("/evidence/")
    # The evidence records which copy it examined: the incorrect final report.
    [outcome] = result.validation_evidence[0].checks
    covered = {c.deliverable: c.sha256 for c in outcome.covered}
    assert covered["report_path"] == entry["sha256"]


def test_15_correct_decoy_summary_and_incorrect_final_summary_is_rejected(workspaces):
    wrong = copy.deepcopy(CORRECT)
    wrong["total_received"] = 17273.36
    script = [
        *_writes(summary=wrong),
        call("output.write", path="/out/decoy_summary.json", content=json.dumps(CORRECT)),
        _final(),
    ]
    result, sink, backend = _run(workspaces, script, contract=_task(DATA))
    assert "total_received is 17273.36" in _rejected_by_validation(result, sink)
    [run] = _runs(backend)
    assert run["deliverables"]["reconciliation_summary"]["value"] == wrong


# --- 16-18: no downgrade of the standard ----------------------------------------------


def test_16_risk_class_downgrade_does_not_bypass_validation(workspaces):
    # The director picks "low" and names no check; the agent rule still requires it.
    contract = _contract(
        risk_policy={"risk_class": "low"},
        validation_policy={"max_correction_cycles": 0},
    )
    result, sink, backend = _run(
        workspaces, [plan()], contract=contract, policy=_policy(checks=(CHECK,))
    )
    # It cannot run without the task's data, so the task is refused before any work.
    _rejected_at_admission(result, sink, backend, "invalid_check_params")
    # With the data supplied, the required check examines the report and rejects it.
    contract = _task(DATA, risk_policy={"risk_class": "low"})
    result, sink, _ = _run(
        workspaces,
        [*_writes(report=WRONG_REPORT), _final()],
        contract=contract,
        policy=_policy(checks=(CHECK,)),
    )
    assert "net_difference as 2,074.74" in _rejected_by_validation(result, sink)
    # The shipped configuration has that agent rule.
    cfg = load_config(EXAMPLE / "runtime.yaml")
    assert CHECK in cfg.global_policy.agent_rule(AGENT).checks


def test_17_excessive_tolerance_parameter_is_rejected(workspaces):
    result, sink, backend = _run(
        workspaces,
        [*_writes(), _final()],
        contract=_task({**DATA, "tolerance": "1000000"}),
    )
    detail = _rejected_at_admission(result, sink, backend, "invalid_check_params")
    assert "'tolerance' is not a parameter the operator allows" in detail


def test_18_one_cent_financial_discrepancy_is_rejected(workspaces):
    wrong = copy.deepcopy(CORRECT)
    wrong["discrepancies"][0]["received_amount"] = 4000.01
    result, sink, _ = _run(workspaces, [*_writes(summary=wrong), _final()], contract=_task(DATA))
    text = _rejected_by_validation(result, sink)
    assert "INV-1003: difference -250.00 is not received - invoiced (-249.99)" in text


# --- 19-20: reduced coverage only through an authorised profile (VAL-17) -------------


def test_19_authorised_summary_only_workflow_is_accepted(workspaces):
    classes = dict(DEFAULT_RISK_CLASSES)
    classes["summary-only"] = RiskClass(checks=(SUMMARY_ONLY,))
    policy = GlobalPolicy(approval_at=None, risk_classes=tuple(classes.items()))
    contract = _contract(
        deliverables=[SUMMARY_D],
        risk_policy={"risk_class": "summary-only"},
        validation_policy={
            "max_correction_cycles": 0,
            "checks": [{"id": SUMMARY_ONLY, "params": DATA}],
        },
    )
    result, _, backend = _run(
        workspaces,
        [*_writes(report=None), final(reconciliation_summary="/out/summary.json")],
        contract=contract,
        checks=_summary_only_registry(),
        policy=policy,
    )
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    [run] = _runs(backend)
    assert run["params"]["scope"] == "summary_only" and "report" not in run["params"]
    [outcome] = result.validation_evidence[0].checks
    assert outcome.id == SUMMARY_ONLY
    assert [c.deliverable for c in outcome.covered] == ["reconciliation_summary"]


def test_20_unauthorised_summary_only_workflow_is_rejected(workspaces):
    # a) Asking the full check for summary-only scope: not a parameter the task may set.
    result, sink, backend = _run(
        workspaces, [plan()], contract=_task({**DATA, "scope": "summary_only"})
    )
    _rejected_at_admission(result, sink, backend, "invalid_check_params")
    # b) Naming a profile the operator has not registered.
    contract = _contract(
        validation_policy={"checks": [{"id": SUMMARY_ONLY, "params": DATA}]},
        risk_policy={"risk_class": "low"},
    )
    result, sink, backend = _run(workspaces, [plan()], contract=contract)
    _rejected_at_admission(result, sink, backend, "unknown_check")
    # c) Naming a registered summary-only profile for an agent whose rule requires the
    #    full check: the full check still runs and examines the report.
    both = {
        "max_correction_cycles": 0,
        "checks": [{"id": SUMMARY_ONLY, "params": DATA}, {"id": CHECK, "params": DATA}],
    }
    result, sink, _ = _run(
        workspaces,
        [*_writes(report=WRONG_REPORT), _final()],
        contract=_contract(risk_policy={"risk_class": "low"}, validation_policy=both),
        checks=_summary_only_registry(),
        policy=_policy(checks=(CHECK,)),
    )
    assert "net_difference as 2,074.74" in _rejected_by_validation(result, sink)
    # ... and dropping the report deliverable to suit the weaker profile is refused.
    result, sink, backend = _run(
        workspaces,
        [plan()],
        contract=_contract(
            deliverables=[SUMMARY_D],
            risk_policy={"risk_class": "low"},
            validation_policy={"checks": [{"id": SUMMARY_ONLY, "params": DATA}]},
        ),
        checks=_summary_only_registry(),
        policy=_policy(checks=(CHECK,)),
    )
    _rejected_at_admission(result, sink, backend, "invalid_check_params")


# --- 21-22: fail closed --------------------------------------------------------------

PASS_WITHOUT_COVERAGE = 'print(\'{"passed": true, "findings": []}\')\n'
PASS_WITH_WRONG_HASH = (
    "import json, sys\n"
    "req = json.load(sys.stdin)\n"
    "checked = [{'deliverable': n, 'sha256': '0' * 64} for n in req['deliverables']]\n"
    "print(json.dumps({'passed': True, 'findings': [], 'checked': checked}))\n"
)
PASS_SUMMARY_ONLY = (
    "import json, sys\n"
    "req = json.load(sys.stdin)\n"
    "e = req['deliverables']['reconciliation_summary']\n"
    "checked = [{'deliverable': 'reconciliation_summary', 'sha256': e['sha256']}]\n"
    "print(json.dumps({'passed': True, 'findings': [], 'checked': checked}))\n"
)
COVERAGE_RULES = {
    "summary": ParamRule(
        fixed="reconciliation_summary", deliverable=DeliverableRule(("structured",))
    ),
    "report": ParamRule(fixed="report_path", deliverable=DeliverableRule(("artifact",))),
}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (PASS_WITHOUT_COVERAGE, "passed without confirming it examined"),
        (PASS_SUMMARY_ONLY, "passed without confirming it examined 'report_path'"),
        (PASS_WITH_WRONG_HASH, "examined a different"),
    ],
    ids=["no-coverage", "partial-coverage", "wrong-copy"],
)
def test_21_validator_that_omits_required_coverage_fails_closed(
    workspaces, tmp_path, source, expected
):
    result, sink, _ = _run(
        workspaces,
        [*_writes(report=WRONG_REPORT), _final()],
        contract=_contract(
            validation_policy={"max_correction_cycles": 2, "checks": [{"id": CHECK}]}
        ),
        checks=_custom_check(tmp_path, source, COVERAGE_RULES),
    )
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "validation_unavailable"
    assert expected in result.failure_report.detail
    assert len(result.validation_evidence) == 1  # no correction cycles
    assert "validation.passed" not in sink.types() and "task.completed" not in sink.types()


def test_21b_reference_check_misconfigured_without_report_fails_closed(workspaces):
    # An operator registration that leaves the report open: the check itself refuses.
    rules = dict(_registry_with().get(CHECK).params)
    rules["report"] = ParamRule(pattern="[a-z_]+")
    result, *_ = _run(
        workspaces,
        [*_writes(report=WRONG_REPORT), _final()],
        contract=_task(DATA),
        checks=_registry_with(params=rules),
    )
    assert result.failure_report.reason == "validation_unavailable"
    assert "report parameter is required" in result.failure_report.detail


@pytest.mark.parametrize(
    "source", ["import sys\nsys.exit(1)\n", "print('not a verdict')\n", "raise SystemExit(3)\n"]
)
def test_22_validator_unavailable_fails_closed(workspaces, tmp_path, source):
    result, sink, _ = _run(
        workspaces,
        [*_writes(), _final()],
        contract=_contract(validation_policy={"checks": [{"id": CHECK}]}),
        checks=_custom_check(tmp_path, source, COVERAGE_RULES),
    )
    assert result.failure_report.reason == "validation_unavailable"
    assert "task.completed" not in sink.types()


def test_22b_no_execution_environment_rejects_the_task():
    from conftest import MODEL, FixedClock, activate, make_definition

    from crowsnest_runtime import AgentRuntime, InMemoryRegistry
    from crowsnest_runtime.adapters.models import FixedModelRouter, ScriptedModel
    from crowsnest_runtime.adapters.sinks import InMemoryEventSink

    reg = InMemoryRegistry()
    activate(reg, make_definition(name=AGENT))
    rt = AgentRuntime(
        registry=reg,
        models=FixedModelRouter({MODEL: ScriptedModel([plan()])}),
        environment=None,
        events=InMemoryEventSink(),
        clock=FixedClock(),
        global_policy=_policy(),
        checks=_registry_with(),
    )
    result = rt.run(_task(DATA))
    assert result.failure_report.reason == "environment_unavailable"


# --- VAL-16: defence in depth --------------------------------------------------------


def _check_directly(tmp_path: Path, mutate) -> subprocess.CompletedProcess:
    shared = tmp_path / "shared"
    shared.mkdir()
    for name in ("invoices.csv", "payments.csv"):
        shutil.copy(EXAMPLE / "data" / name, shared / name)
    summary = json.dumps(CORRECT).encode()
    (tmp_path / "summary.json").write_bytes(summary)
    (tmp_path / "report.md").write_bytes(REPORT.encode())
    payload = {
        "protocol": 1,
        "params": {
            "invoices": "r/invoices.csv",
            "payments": "r/payments.csv",
            "summary": "reconciliation_summary",
            "report": "report_path",
        },
        "deliverables": {
            "reconciliation_summary": {
                "kind": "structured",
                "value": CORRECT,
                "file": str(tmp_path / "summary.json"),
                "sha256": hashlib.sha256(summary).hexdigest(),
            },
            "report_path": {
                "kind": "artifact",
                "media_type": "text/markdown",
                "file": str(tmp_path / "report.md"),
                "sha256": hashlib.sha256(REPORT.encode()).hexdigest(),
            },
        },
        "shared": {},
        "inputs": {
            name: {
                "ref": f"r/{name}.csv",
                "file": str(shared / f"{name}.csv"),
                "sha256": hashlib.sha256((shared / f"{name}.csv").read_bytes()).hexdigest(),
            }
            for name in ("invoices", "payments")
        },
    }
    mutate(payload, tmp_path)
    return subprocess.run(
        [sys.executable, "-I", "-B", str(CHECK_DIR / "check.py")],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
    )


def test_reference_check_confirms_what_it_examined(tmp_path):
    proc = _check_directly(tmp_path, lambda p, t: None)
    assert proc.returncode == 0, proc.stderr
    verdict = json.loads(proc.stdout)
    assert verdict["passed"]
    assert {c["deliverable"] for c in verdict["checked"] if "deliverable" in c} == {
        "reconciliation_summary",
        "report_path",
    }
    assert {c["input"] for c in verdict["checked"] if "input" in c} == {"invoices", "payments"}


def _drop_report(p, t):
    del p["params"]["report"]


def _tamper_report(p, t):
    (t / "report.md").write_text(WRONG_REPORT)


def _substitute_summary(p, t):
    p["deliverables"]["reconciliation_summary"]["value"] = {**CORRECT, "total_received": 1}


def _no_hash(p, t):
    del p["deliverables"]["report_path"]["sha256"]


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (_drop_report, "report parameter is required"),
        (_tamper_report, "does not match its recorded hash"),
        (_substitute_summary, "value is not its file's content"),
        (_no_hash, "has no evidence file and hash"),
    ],
    ids=["no-report-param", "tampered-copy", "substituted-summary", "unhashed"],
)
def test_reference_check_refuses_anything_but_the_hashed_evidence(tmp_path, mutate, message):
    proc = _check_directly(tmp_path, mutate)
    assert proc.returncode == 2 and proc.stdout == ""
    assert message in proc.stderr


def test_every_mandatory_check_must_pass_before_validation_passed(workspaces, tmp_path):
    failing = _custom_check(
        tmp_path, 'print(\'{"passed": false, "findings": ["second check disagrees"]}\')\n', {}
    ).get(CHECK)
    reg = _registry_with()
    reg.add(CheckSpec(**{**failing.__dict__, "id": "second.check"}))
    classes = dict(DEFAULT_RISK_CLASSES)
    classes["financial"] = RiskClass(checks=(CHECK, "second.check"))
    policy = GlobalPolicy(approval_at=None, risk_classes=tuple(classes.items()))
    result, sink, _ = _run(
        workspaces, [*_writes(), _final()], contract=_task(DATA), checks=reg, policy=policy
    )
    text = _rejected_by_validation(result, sink)
    assert "check second.check: second check disagrees" in text
    assert [(c.id, c.passed) for c in result.validation_evidence[0].checks] == [
        (CHECK, True),
        ("second.check", False),
    ]


# --- VAL-17: compatibility and configuration -----------------------------------------


def test_checks_without_coverage_rules_keep_working(workspaces, tmp_path):
    # A non-financial check with no deliverable-bound parameters need not report coverage.
    reg = _custom_check(tmp_path, PASS_WITHOUT_COVERAGE, {})
    result, *_ = _run(
        workspaces,
        [*_writes(), _final()],
        contract=_contract(
            risk_policy={"risk_class": "low"},
            validation_policy={"checks": [{"id": CHECK}]},
        ),
        checks=reg,
        policy=GlobalPolicy(approval_at=None),
    )
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    assert result.validation_evidence[0].checks[0].covered == ()


def test_agent_rules_require_coverage_whatever_the_director_chooses():
    policy = GlobalPolicy(
        approval_at=None,
        agent_rules=((AGENT, AgentValidationRule(checks=(CHECK,))),),
    )
    assert policy.agent_rule(AGENT).checks == (CHECK,)


def test_shipped_example_declares_mandatory_coverage():
    cfg = load_config(EXAMPLE / "runtime.yaml")
    rules = cfg.checks.get(CHECK).params
    assert rules["summary"].fixed == "reconciliation_summary"
    assert rules["summary"].deliverable == DeliverableRule(("structured",))
    assert rules["report"].fixed == "report_path"
    assert rules["report"].deliverable == DeliverableRule(("artifact",), ("text/markdown",))
    assert "scope" not in rules  # reduced coverage is not on offer to tasks
    task = load_task(EXAMPLE / "task.yaml")
    params = cfg.checks.get(CHECK).resolve_params(task.validation_policy.checks[0].params)
    assert cfg.checks.get(CHECK).coverage_problems(params, task.deliverables) == []


@pytest.mark.parametrize(
    ("rule", "message"),
    [
        ("{type: decimal, deliverable: {}}", "only a string parameter can name a deliverable"),
        ("{deliverable: {kinds: []}}", "kinds"),
        ("{deliverable: {kinds: [file]}}", "kinds"),
        ("{deliverable: {media_types: [image/png]}}", "media_types"),
    ],
)
def test_coverage_rules_in_configuration_are_checked(tmp_path, rule, message):
    code = tmp_path / "check"
    code.mkdir()
    (code / "check.py").write_text("print(1)\n")
    (tmp_path / "runtime.yaml").write_text(
        "agents_dir: null\nchecks:\n"
        f"  - {{id: demo, version: 1, path: check, command: [python3, /check/check.py], "
        f"sha256: {directory_digest(code)}, params: {{target: {rule}}}}}\n"
    )
    with pytest.raises(ConfigError, match=message):
        load_config(tmp_path / "runtime.yaml")


def test_deliverable_rule_needs_known_kinds():
    with pytest.raises(CheckRegistryError):
        DeliverableRule(("file",))
