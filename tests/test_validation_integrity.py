"""Phase 4.2: financial integrity of validation (ADR-44). Synthetic data only.

Regression tests for the Phase 4.1 acceptance defects (VAL-14):

- P4.1-01: the reference check accepted a report that reversed the sign of the
  net difference, because it searched for absolute amounts anywhere in the text.
  Report figures are now bound to their fields and signed (VAL-11).
- P4.1-02: a task passed ``tolerance: "1000000"`` and an inconsistent result
  passed. The operator now declares the parameters a check accepts and their
  bounds; the reference check compares exact cents and refuses parameters it
  does not know (VAL-12, VAL-13).
"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from conftest import final, plan
from test_result_integrity import (
    CHECK,
    CHECK_DIR,
    CORRECT,
    EXAMPLE,
    KEYS,
    PARAMS,
    REPORT,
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
from crowsnest_runtime.policy.gate import DEFAULT_RISK_CLASSES, GlobalPolicy, RiskClass
from crowsnest_runtime.validation.checks import (
    CheckParamsError,
    CheckRegistryError,
    CheckSpec,
    ParamRule,
    directory_digest,
    resolve_params,
)

# The independent acceptance fixture: net difference -282.75 (a shortfall).
INVOICES = (
    "invoice_id,amount_aud\nINV-7201,100.00\nINV-7202,200.00\nINV-7203,300.00\n"
    "INV-7204,400.00\nINV-7205,500.00\n"
)
PAYMENTS = (
    "invoice_id,amount_aud\nINV-7201,80.00\nINV-7202,220.00\nINV-7204,200.00\n"
    "INV-7204,200.00\nINV-7205,500.00\nINV-7299,17.25\n"
)
ROWS = [
    ("INV-7201", "underpaid", 100, 80, -20),
    ("INV-7202", "overpaid", 200, 220, 20),
    ("INV-7203", "unpaid", 300, 0, -300),
    ("INV-7204", "duplicate_payment", 400, 400, 0),
    ("INV-7299", "unknown_invoice", 0, 17.25, 17.25),
]
SUMMARY = {
    "total_invoiced": 1500,
    "total_received": 1217.25,
    "net_difference": -282.75,
    "discrepancies": [dict(zip(KEYS, r, strict=True)) for r in ROWS],
}
TOTALS = "Total invoiced: 1500.00\nTotal received: 1217.25\nNet difference: {net}\n"
LINES = "\n".join(f"{r[0]} {r[1].replace('_', ' ')} {r[4]:.2f}" for r in ROWS) + "\n"
PROSE = TOTALS.format(net="-282.75") + LINES
TABLE = """# Reconciliation

| Measure | Amount | Position |
|---|---|---|
| Total invoiced | $1,500.00 | |
| Total received | $1,217.25 | |
| Net difference | −$282.75 | Shortfall |

| Invoice | Type | Invoiced | Received | Difference |
|---|---|---:|---:|---:|
| INV-7201 | underpaid | 100.00 | 80.00 | -20.00 |
| INV-7202 | overpaid | 200.00 | 220.00 | +20.00 |
| INV-7203 | unpaid | 300.00 | 0.00 | (300.00) |
| INV-7204 | duplicate payment | 400.00 | 400.00 | 0.00 |
| INV-7299 | unknown invoice | 0.00 | 17.25 | 17.25 |
| **Total** | | 1,500.00 | 1,217.25 | -282.75 |
"""


@pytest.fixture
def workspaces(tmp_path):
    # The shipped data in a shared workspace, as in test_result_integrity.
    wm = WorkspaceManager(tmp_path / "ws")
    shared = wm.root / "shared" / "recon"
    shared.mkdir()
    for name in ("invoices.csv", "payments.csv"):
        shutil.copy(EXAMPLE / "data" / name, shared / name)
    return wm


def judge(
    report: str | None,
    summary: Any = SUMMARY,
    params: dict[str, Any] | None = None,
    *,
    tmp: Path,
    invoices: str = INVOICES,
    payments: str = PAYMENTS,
) -> subprocess.CompletedProcess:
    """Run the reference check on one protocol input, as the runtime would."""
    shared = tmp / "shared"
    shared.mkdir(exist_ok=True)
    (shared / "invoices.csv").write_text(invoices)
    (shared / "payments.csv").write_text(payments)
    deliverables: dict[str, Any] = {
        "reconciliation_summary": {"kind": "structured", "value": summary},
    }
    if report is not None:
        (tmp / "report.md").write_text(report, encoding="utf-8")
        deliverables["report_path"] = {
            "kind": "artifact",
            "media_type": "text/markdown",
            "file": str(tmp / "report.md"),
        }
    payload = {
        "protocol": 1,
        "check": {"id": CHECK, "version": 1},
        "task_id": "t",
        "params": params
        if params is not None
        else {**PARAMS, "invoices": "r/invoices.csv", "payments": "r/payments.csv"},
        "deliverables": deliverables,
        "shared": {"r": str(shared)},
    }
    return subprocess.run(
        [sys.executable, "-I", "-B", str(CHECK_DIR / "check.py")],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
    )


def verdict(report: str | None, summary: Any = SUMMARY, **kw: Any) -> tuple[bool, str]:
    proc = judge(report, summary, **kw)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    return out["passed"], " | ".join(out["findings"])


# --- P4.1-01: signed, field-bound report figures (VAL-11) ---------------------------


@pytest.mark.parametrize(
    "report",
    [
        PROSE,
        TABLE,
        TOTALS.format(net="−$282.75") + LINES,  # minus sign
        TOTALS.format(net="$-282.75") + LINES,
        TOTALS.format(net="(282.75)") + LINES,  # accounting negative
        TOTALS.format(net="282.75 shortfall") + LINES,  # unsigned with its direction
        TOTALS.format(net="-$282.75 (shortfall)") + LINES,
        "Total received of 1,217.25 against total invoiced of 1,500.00 leaves a "
        "net difference of -282.75.\n" + LINES,
        "| Total invoiced | Total received | Net difference |\n|---|---|---|\n"
        "| 1500.00 | 1217.25 | -282.75 |\n\n" + LINES,  # totals as columns
    ],
    ids=[
        "prose",
        "tables",
        "minus-sign",
        "dollar-minus",
        "parentheses",
        "shortfall-word",
        "sign-and-word",
        "sentence",
        "totals-as-columns",
    ],
)
def test_correctly_signed_reports_pass(tmp_path, report):
    passed, findings = verdict(report, tmp=tmp_path)
    assert passed, findings


@pytest.mark.parametrize(
    ("net", "why"),
    [
        ("282.75", "as 282.75 (282.75)"),  # the acceptance probe: the sign dropped
        ("+$282.75", "as +$282.75 (282.75)"),
        ("+$282.75 Surplus", "as +$282.75 (282.75)"),  # the reported defect
        ("$282.75 surplus", "as $282.75 (282.75)"),
        ("-282.75 surplus", "signed one way but described as a surplus"),
        ("+282.75 shortfall", "signed one way but described as a shortfall"),
    ],
)
def test_reversed_net_difference_sign_is_rejected(tmp_path, net, why):
    # The summary is correct; only the human-readable report is wrong.
    passed, findings = verdict(TOTALS.format(net=net) + LINES, tmp=tmp_path)
    assert not passed
    assert "net_difference" in findings and why in findings
    assert "-282.75" in findings  # the finding states the correct figure


def test_reversed_sign_in_a_totals_table_is_rejected(tmp_path):
    bad = TABLE.replace(
        "| Net difference | −$282.75 | Shortfall |", "| Net difference | +$282.75 | Surplus |"
    )
    passed, findings = verdict(bad, tmp=tmp_path)
    assert not passed and "net_difference as +$282.75" in findings


def test_figures_must_belong_to_their_own_field(tmp_path):
    # Both figures appear in the report, so an "appears anywhere" search passed.
    swapped = PROSE.replace("Total invoiced: 1500.00", "Total invoiced: 1217.25").replace(
        "Total received: 1217.25", "Total received: 1500.00"
    )
    passed, findings = verdict(swapped, tmp=tmp_path)
    assert not passed
    assert "total_invoiced as 1217.25" in findings and "total_received as 1500.00" in findings


def test_every_statement_of_a_total_is_checked(tmp_path):
    # Right once, wrong again later: still wrong.
    bad = PROSE + "\nIn short, the net difference is a surplus of 282.75.\n"
    passed, findings = verdict(bad, tmp=tmp_path)
    assert not passed and "net_difference as 282.75" in findings


def test_a_total_must_be_stated_with_its_label(tmp_path):
    unlabelled = "Figures: 1500.00, 1217.25 and -282.75.\n" + LINES
    passed, findings = verdict(unlabelled, tmp=tmp_path)
    assert not passed
    for key in ("total_invoiced", "total_received", "net_difference"):
        assert f"does not state {key}" in findings


@pytest.mark.parametrize(
    ("old", "new", "finding"),
    [
        # Table cells are read by column header, with their sign.
        (
            "| underpaid | 100.00 | 80.00 | -20.00 |",
            "| underpaid | 100.00 | 80.00 | +20.00 |",
            "difference of INV-7201 as +20.00",
        ),
        (
            "| overpaid | 200.00 | 220.00 | +20.00 |",
            "| overpaid | 200.00 | 220.00 | -20.00 |",
            "difference of INV-7202 as -20.00",
        ),
        (
            "| unpaid | 300.00 | 0.00 | (300.00) |",
            "| unpaid | 300.00 | 0.00 | 300.00 |",
            "difference of INV-7203 as 300.00",
        ),
        # A figure in the wrong column is wrong, even though it is in the data.
        (
            "| underpaid | 100.00 | 80.00 |",
            "| underpaid | 80.00 | 100.00 |",
            "invoiced of INV-7201 as 80.00",
        ),
        # Another invoice's figure is wrong for this invoice.
        (
            "| overpaid | 200.00 | 220.00 |",
            "| overpaid | 300.00 | 220.00 |",
            "invoiced of INV-7202 as 300.00",
        ),
        # A totals row in the discrepancy table.
        (
            "| **Total** | | 1,500.00 | 1,217.25 | -282.75 |",
            "| **Total** | | 1,500.00 | 1,217.25 | 282.75 |",
            "net_difference as 282.75",
        ),
        # Words contradicting the difference.
        (
            "| INV-7202 | overpaid |",
            "| INV-7202 | overpaid (shortfall) |",
            "describes INV-7202 as a shortfall",
        ),
        (
            "| INV-7201 | underpaid |",
            "| INV-7201 | underpaid (surplus) |",
            "describes INV-7201 as a surplus",
        ),
    ],
)
def test_discrepancy_table_figures_are_bound_and_signed(tmp_path, old, new, finding):
    assert old in TABLE
    passed, findings = verdict(TABLE.replace(old, new), tmp=tmp_path)
    assert not passed and finding in findings


@pytest.mark.parametrize(
    ("old", "new", "finding"),
    [
        ("INV-7201 underpaid -20.00", "INV-7201 underpaid 25.00", "not one of its figures"),
        ("INV-7201 underpaid -20.00", "INV-7201 underpaid +20.00", "the sign is wrong"),
        (
            "INV-7201 underpaid -20.00",
            "INV-7201 underpaid, a surplus of 20.00",
            "describes INV-7201 as a surplus",
        ),
    ],
)
def test_prose_figures_about_an_invoice_must_be_its_own(tmp_path, old, new, finding):
    passed, findings = verdict(PROSE.replace(old, new), tmp=tmp_path)
    assert not passed and finding in findings


def test_non_amounts_are_not_mistaken_for_figures(tmp_path):
    # Invoice numbers, counts, dates and percentages are not amounts.
    report = PROSE + "\nINV-7201 was paid 80.00 on 2026-11-30, 80.00% of 100.00 (1 payment).\n"
    passed, findings = verdict(report, tmp=tmp_path)
    assert passed, findings


def test_shipped_report_still_passes(tmp_path):
    shipped_inv = (EXAMPLE / "data" / "invoices.csv").read_text()
    shipped_pay = (EXAMPLE / "data" / "payments.csv").read_text()
    passed, findings = verdict(
        REPORT, CORRECT, tmp=tmp_path, invoices=shipped_inv, payments=shipped_pay
    )
    assert passed, findings


def test_reversed_report_sign_fails_the_task_end_to_end(workspaces):
    # The shipped data has a -2,074.74 shortfall; the summary is right, the report is not.
    bad = REPORT.replace("Net difference: -2,074.74", "Net difference: +2,074.74 (surplus)")
    result, *_ = _run(workspaces, [*_writes(report=bad), _final()])
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "validation_failed"
    assert "net_difference as +2,074.74" in _deficiencies(result)
    assert not result.deliverables


# --- P4.1-02: no task can loosen the validation standard (VAL-12, VAL-13) ------------


def _inconsistent() -> dict:
    wrong = copy.deepcopy(CORRECT)
    wrong["discrepancies"][0]["difference"] = -249  # received - invoiced is -250
    return wrong


def test_director_tolerance_is_refused_before_any_work(workspaces):
    # The acceptance probe: an inconsistent result with tolerance "1000000".
    contract = _contract(
        validation_policy={
            "max_correction_cycles": 0,
            "checks": [{"id": CHECK, "params": {**PARAMS, "tolerance": "1000000"}}],
        }
    )
    result, sink, backend = _run(
        workspaces, [*_writes(summary=_inconsistent()), _final()], contract=contract
    )
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "invalid_check_params"
    assert "'tolerance' is not a parameter the operator allows" in result.failure_report.detail
    assert not result.deliverables
    assert "task.started" not in sink.types() and "task.completed" not in sink.types()
    assert backend.check_runs == []


def test_the_check_refuses_a_tolerance_even_if_misconfigured(workspaces, tmp_path):
    # Defence in depth: an operator rule that lets a tolerance through still gets no verdict.
    rules = {**_registry_with().get(CHECK).params, "tolerance": ParamRule(type="decimal")}
    contract = _contract(
        validation_policy={
            "max_correction_cycles": 0,
            "checks": [{"id": CHECK, "params": {**PARAMS, "tolerance": "1000000"}}],
        }
    )
    result, *_ = _run(
        workspaces,
        [*_writes(summary=_inconsistent()), _final()],
        contract=contract,
        checks=_registry_with(params=rules),
    )
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "validation_unavailable"
    assert "unknown parameter(s) ['tolerance']" in result.failure_report.detail
    proc = judge(
        PROSE,
        params={
            "invoices": "r/invoices.csv",
            "payments": "r/payments.csv",
            "report": "report_path",
            "tolerance": "1000000",
        },
        tmp=tmp_path,
    )
    assert proc.returncode == 2 and proc.stdout == ""


def test_the_inconsistency_is_found_without_any_tolerance(workspaces):
    result, *_ = _run(workspaces, [*_writes(summary=_inconsistent()), _final()])
    assert result.status is TaskStatus.FAILED
    assert "INV-1003: difference -249.00 is not received - invoiced (-250.00)" in _deficiencies(
        result
    )


@pytest.mark.parametrize(
    ("value", "passes"),
    [
        (-282.75, True),
        (-282.75000000000003, True),  # binary rounding in the agent's code
        (-282.749, True),  # rounds to the same cent
        (-282.74, False),  # one cent is a difference
        (-282.76, False),
    ],
)
def test_amounts_are_compared_in_exact_cents(tmp_path, value, passes):
    summary = copy.deepcopy(SUMMARY)
    summary["net_difference"] = value
    passed, findings = verdict(
        None,
        summary,
        tmp=tmp_path,
        params={"invoices": "r/invoices.csv", "payments": "r/payments.csv"},
    )
    assert passed is passes, findings


# --- the generic mechanism: operator rules bound task parameters ---------------------


def test_bounds_can_be_tightened_never_loosened():
    rules = {
        "tolerance": ParamRule(
            type="decimal", default="0.01", minimum=Decimal(0), maximum=Decimal("0.01")
        )
    }
    assert resolve_params("c", rules, {}) == {"tolerance": "0.01"}
    assert resolve_params("c", rules, {"tolerance": "0.001"}) == {"tolerance": "0.001"}
    assert resolve_params("c", rules, {"tolerance": 0}) == {"tolerance": "0"}
    for loose in ("1000000", 1e6, "0.0100001", "1E+6", "-1"):
        with pytest.raises(CheckParamsError, match="operator (maximum|minimum)"):
            resolve_params("c", rules, {"tolerance": loose})
    for junk in ("NaN", "Infinity", "-inf", True, None, [], "1,0", "0x10"):
        with pytest.raises(CheckParamsError, match="tolerance"):
            resolve_params("c", rules, {"tolerance": junk})


def test_fixed_values_unknown_names_and_required_parameters():
    rules = {
        "mode": ParamRule(fixed="strict", enum=("strict", "lenient")),
        "source": ParamRule(required=True, pattern=r"[a-z]+/[a-z]+\.csv"),
        "limit": ParamRule(type="integer", maximum=Decimal(10)),
        "verbose": ParamRule(type="boolean", default=False),
    }
    assert resolve_params("c", rules, {"source": "a/b.csv", "mode": "strict"}) == {
        "mode": "strict",
        "source": "a/b.csv",
        "verbose": False,
    }
    with pytest.raises(CheckParamsError) as exc:
        resolve_params("c", rules, {"mode": "lenient", "limit": 11, "extra": 1, "verbose": "yes"})
    text = str(exc.value)
    for problem in (
        "'mode' is fixed by the operator",
        "'source' is required",
        "'limit' is above the operator maximum 10",
        "'extra' is not a parameter the operator allows",
        "'verbose' must be true or false",
    ):
        assert problem in text
    for path in ("../etc/passwd.csv", "a/b.csv\n", "A/b.csv", "a/b.csvx"):
        with pytest.raises(CheckParamsError, match="pattern"):
            resolve_params("c", rules, {"source": path})
    # A check that declares no parameters accepts none.
    with pytest.raises(CheckParamsError, match="'x' is not a parameter"):
        resolve_params("c", {}, {"x": 1})


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"type": "decimal", "default": "5", "maximum": Decimal(1)}, "default value"),
        ({"type": "decimal", "fixed": "x"}, "fixed value"),
        ({"type": "decimal", "minimum": Decimal(2), "maximum": Decimal(1)}, "minimum is greater"),
        ({"type": "string", "maximum": Decimal(1)}, "decimal and integer only"),
        ({"type": "decimal", "pattern": "x"}, "string parameters only"),
        ({"pattern": "("}, "invalid pattern"),
        ({"fixed": "a", "default": "b"}, "both fixed and default"),
        ({"enum": ("a", 1)}, "enum value"),
    ],
)
def test_operator_rules_are_themselves_checked(kw, message):
    with pytest.raises(CheckRegistryError, match=message):
        ParamRule(**kw)


def test_param_rules_in_runtime_config(tmp_path):
    code = tmp_path / "check"
    code.mkdir()
    (code / "check.py").write_text("print(1)\n")
    from crowsnest_runtime.validation.checks import directory_digest

    def config(params: str) -> Path:
        (tmp_path / "runtime.yaml").write_text(
            "agents_dir: null\nchecks:\n"
            f"  - {{id: demo, version: 1, path: check, command: [python3, /check/check.py], "
            f"sha256: {directory_digest(code)}, params: {params}}}\n"
        )
        return tmp_path / "runtime.yaml"

    cfg = load_config(config("{tolerance: {type: decimal, maximum: '0.01', default: '0'}}"))
    spec = cfg.checks.get("demo")
    assert spec.resolve_params({}) == {"tolerance": "0"}
    with pytest.raises(CheckParamsError):
        spec.resolve_params({"tolerance": "1000000"})
    for bad, message in (
        ("{tolerance: {type: decimal, maximum: '0.01', default: '5'}}", "default value"),
        ("{tolerance: {type: decimal, maximum: 'lots'}}", "not a decimal bound"),
        ("{tolerance: {type: decimal, maximum: 'NaN'}}", "not a finite bound"),
        ("{Bad-Name: {}}", "Bad-Name"),
        ("{x: {kind: string}}", "kind"),
    ):
        with pytest.raises(ConfigError, match=message):
            load_config(config(bad))


def test_policy_required_checks_get_operator_defaults(workspaces):
    # A check the task does not name runs with the operator's defaults and fixed values.
    rules = {
        **_registry_with().get(CHECK).params,
        "invoices": ParamRule(fixed="recon/invoices.csv"),
        "payments": ParamRule(fixed="recon/payments.csv"),
        "report": ParamRule(fixed="report_path"),
    }
    contract = _contract(validation_policy={"max_correction_cycles": 0})
    result, _, backend = _run(
        workspaces, [*_writes(), _final()], contract=contract, checks=_registry_with(params=rules)
    )
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    [run] = backend.check_runs
    assert json.loads(run["stdin"])["params"] == {
        "invoices": "recon/invoices.csv",
        "payments": "recon/payments.csv",
        "report": "report_path",
        "summary": "reconciliation_summary",
    }


def test_shipped_example_accepts_its_task_and_refuses_a_tolerance():
    cfg = load_config(EXAMPLE / "runtime.yaml")
    spec = cfg.checks.get(CHECK)
    [ref] = load_task(EXAMPLE / "task.yaml").validation_policy.checks
    assert spec.resolve_params(ref.params) == dict(ref.params)
    with pytest.raises(CheckParamsError, match="'tolerance' is not a parameter"):
        spec.resolve_params({**ref.params, "tolerance": "1000000"})
    with pytest.raises(CheckParamsError, match="pattern"):
        spec.resolve_params({**ref.params, "invoices": "revenue-recon-synthetic/../x.csv"})


def test_admission_with_no_work_done_for_bad_params(workspaces):
    contract = _contract(
        validation_policy={"checks": [{"id": CHECK, "params": {**PARAMS, "invoices": 5}}]}
    )
    result, sink, _ = _run(workspaces, [plan()], contract=contract)
    assert result.failure_report.reason == "invalid_check_params"
    assert "'invoices' must be a string" in result.failure_report.detail


# --- P4.2-01: report validation cannot be dropped or redirected (VAL-15, VAL-16) ------

DATA_ONLY = {"invoices": PARAMS["invoices"], "payments": PARAMS["payments"]}
WRONG_SIGN = REPORT.replace("Net difference: -2,074.74", "Net difference: 2,074.74")


def _checked(params: dict[str, Any]):
    return _contract(
        validation_policy={"max_correction_cycles": 0, "checks": [{"id": CHECK, "params": params}]}
    )


def _check_params(backend) -> dict[str, Any]:
    [run] = backend.check_runs
    return json.loads(run["stdin"])["params"]


def test_omitted_report_parameter_still_checks_the_report(workspaces):
    # The acceptance probe: right summary, wrong-sign report, no "report" parameter.
    result, _, backend = _run(
        workspaces, [*_writes(report=WRONG_SIGN), _final()], contract=_checked(DATA_ONLY)
    )
    assert result.status is TaskStatus.FAILED, "the report must be checked"
    assert result.failure_report.reason == "validation_failed"
    assert "net_difference as 2,074.74" in _deficiencies(result)
    assert _check_params(backend)["report"] == "report_path"


def test_correct_report_with_omitted_parameter_passes_only_after_report_validation(workspaces):
    result, _, backend = _run(workspaces, [*_writes(), _final()], contract=_checked(DATA_ONLY))
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    assert _check_params(backend) == {
        **DATA_ONLY,
        "summary": "reconciliation_summary",
        "report": "report_path",
    }
    [record] = result.validation_evidence
    assert [(c.id, c.passed) for c in record.checks] == [(CHECK, True)]


def test_policy_required_check_not_named_by_the_task_still_checks_the_report(workspaces):
    # The task names no check at all: the agent rule requires one, with the operator's
    # fixed deliverables, and without the task's data it is refused before any work.
    contract = _contract(
        risk_policy={"risk_class": "low"}, validation_policy={"max_correction_cycles": 0}
    )
    result, *_ = _run(workspaces, [plan()], contract=contract, policy=_policy(checks=(CHECK,)))
    assert result.failure_report.reason == "invalid_check_params"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("report", "reconciliation_summary"),  # point the report check at the summary
        ("report", "other_report"),
        ("report", ""),
        ("report", None),
        ("summary", "report_path"),
        ("summary", "other_summary"),
    ],
)
def test_redirected_deliverable_parameters_are_refused(workspaces, name, value):
    result, sink, backend = _run(
        workspaces,
        [*_writes(report=WRONG_SIGN), _final()],
        contract=_checked({**DATA_ONLY, name: value}),
    )
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "invalid_check_params"
    assert f"'{name}' is fixed by the operator" in result.failure_report.detail
    assert backend.check_runs == [] and "task.started" not in sink.types()


def test_a_task_without_the_report_deliverable_fails_validation(workspaces):
    contract = _checked(DATA_ONLY).model_copy(
        update={"deliverables": _checked(DATA_ONLY).deliverables[:1]}
    )
    result, *_ = _run(
        workspaces,
        [*_writes(report=None), final(reconciliation_summary="/out/summary.json")],
        contract=contract,
    )
    assert result.status is TaskStatus.FAILED
    assert "the report deliverable 'report_path' is not a file" in _deficiencies(result)


def test_summary_only_validation_needs_its_own_authorised_check(workspaces):
    # A workflow that legitimately checks the summary alone uses a separately registered
    # check, which the operator's policy names; it cannot be had by dropping a parameter.
    summary_only = "reconciliation.summary-only"
    reg = _registry_with()
    reg.add(
        CheckSpec(
            id=summary_only,
            version=1,
            digest=directory_digest(CHECK_DIR),
            code_dir=CHECK_DIR,
            command=("python3", "/check/check.py"),
            params={
                **{k: _registry_with().get(CHECK).params[k] for k in ("invoices", "payments")},
                "summary": ParamRule(fixed="reconciliation_summary"),
            },
        )
    )
    classes = dict(DEFAULT_RISK_CLASSES)
    classes["summary-only"] = RiskClass(checks=(summary_only,))
    policy = GlobalPolicy(approval_at=None, risk_classes=tuple(classes.items()))
    contract = _contract(
        risk_policy={"risk_class": "summary-only"},
        validation_policy={
            "max_correction_cycles": 0,
            "checks": [{"id": summary_only, "params": DATA_ONLY}],
        },
    )
    result, _, backend = _run(
        workspaces,
        [*_writes(report=WRONG_SIGN), _final()],
        contract=contract,
        checks=reg,
        policy=policy,
    )
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    assert "report" not in _check_params(backend)
    # Under the financial class, naming the summary-only check does not displace the
    # full check policy requires: without its data it is refused before any work ...
    financial = {"risk_policy": {"risk_class": "financial"}}
    result, *_ = _run(
        workspaces,
        [plan()],
        contract=_contract(**financial, validation_policy=contract.validation_policy),
        checks=reg,
        policy=_policy(),
    )
    assert result.failure_report.reason == "invalid_check_params"
    assert f"check {CHECK}: 'invoices' is required" in result.failure_report.detail
    # ... and with it, the full check reads the report and rejects it.
    both = {
        "max_correction_cycles": 0,
        "checks": [
            {"id": summary_only, "params": DATA_ONLY},
            {"id": CHECK, "params": DATA_ONLY},
        ],
    }
    result, *_ = _run(
        workspaces,
        [*_writes(report=WRONG_SIGN), _final()],
        contract=_contract(**financial, validation_policy=both),
        checks=reg,
        policy=_policy(),
    )
    assert result.status is TaskStatus.FAILED
    assert "net_difference as 2,074.74" in _deficiencies(result)


def test_shipped_example_fixes_the_checked_deliverables():
    rules = load_config(EXAMPLE / "runtime.yaml").checks.get(CHECK).params
    assert rules["summary"].fixed == "reconciliation_summary"
    assert rules["report"].fixed == "report_path"
    # And the shipped task declares both deliverables under those names.
    task = load_task(EXAMPLE / "task.yaml")
    assert {d.name for d in task.deliverables} >= {"reconciliation_summary", "report_path"}
