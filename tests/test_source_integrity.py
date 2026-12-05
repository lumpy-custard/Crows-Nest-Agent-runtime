"""Phase 4.4: validation source integrity (ADR-46). Synthetic data only.

Finding P4.3-01: with write access to the shared workspace holding the source
CSVs, the agent changed a payment, and the independent check recomputed its
expected figures from the changed data. Neither calculation was anchored to the
original source.

An agent must not be able to change the authoritative evidence its own work is
validated against. Operators declare authoritative inputs; their workspace must
be granted read-only; the runtime snapshots them before the agent's first step,
outside every agent mount, binds them to the task by hash, and checks judge the
snapshot.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
from conftest import MODEL, FixedClock, activate, final, make_definition, plan
from test_result_integrity import (
    AGENT,
    CHECK,
    CHECK_DIR,
    CORRECT,
    EXAMPLE,
    PARAMS,
    REPORT,
    LocalCheckBackend,
    _contract,
    _deficiencies,
    _final,
    _policy,
    _registry_with,
    _run,
    _writes,
)

from crowsnest_runtime import AgentRuntime, InMemoryRegistry, TaskStatus
from crowsnest_runtime.adapters.models import FixedModelRouter, ScriptedModel
from crowsnest_runtime.adapters.sinks import InMemoryEventSink
from crowsnest_runtime.config import ConfigError, load_config
from crowsnest_runtime.core.journal import Control, InMemoryJournal
from crowsnest_runtime.core.ports import InputRequest, InputUnavailable
from crowsnest_runtime.execution.environment import ContainerEnvironmentProvider
from crowsnest_runtime.execution.inputs import MANIFEST, InputStore
from crowsnest_runtime.execution.workspace import SharedMount, WorkspaceManager
from crowsnest_runtime.validation.checks import (
    CheckParamsError,
    CheckRegistryError,
    InputRule,
    ParamRule,
    parse_input_ref,
)

DATA = {"invoices": PARAMS["invoices"], "payments": PARAMS["payments"]}
ORIGINAL_PAYMENTS = (EXAMPLE / "data" / "payments.csv").read_text()


# --- the corrected mutation fixture (VAL-23) -------------------------------------------
# The orphan payment INV-9999 is raised by $100, and the result is recomputed from
# the numbers, not by string replacement (the Phase 4.3 probe's replacement turned
# 1,317.25 into 13,117.25, so its report failed for an unrelated reason).

MODIFIED_PAYMENTS = ORIGINAL_PAYMENTS.replace(
    "PAY-5013,INV-9999,2026-10-30,315.25", "PAY-5013,INV-9999,2026-10-30,415.25"
)
MODIFIED = copy.deepcopy(CORRECT)
MODIFIED["total_received"] = 17373.35
MODIFIED["net_difference"] = -1974.74
MODIFIED["discrepancies"][-1].update(received_amount=415.25, difference=415.25)
MODIFIED_REPORT = """# Reconciliation report

Total invoiced: 19,348.09. Total received: 17,373.35. Net difference: -1,974.74.

| Invoice | Finding | Difference |
|---|---|---|
| INV-1003 | underpaid | -250.00 |
| INV-1005 | overpaid | 100.00 |
| INV-1007 | unpaid (no payment) | -2999.99 |
| INV-1009 | duplicate payment | 760.00 |
| INV-9999 | unknown invoice (payment without invoice) | 415.25 |
"""


def _direct(tmp: Path, payments: str, summary: dict, report: str) -> dict[str, Any]:
    """The reference check on one input, built exactly as the runtime builds it."""
    files = {
        "invoices": (EXAMPLE / "data" / "invoices.csv").read_bytes(),
        "payments": payments.encode(),
        "summary": json.dumps(summary).encode(),
        "report": report.encode(),
    }
    for name, data in files.items():
        (tmp / name).write_bytes(data)

    def sha(name: str) -> str:
        return hashlib.sha256(files[name]).hexdigest()

    payload = {
        "protocol": 1,
        "params": {**PARAMS},
        "deliverables": {
            "reconciliation_summary": {
                "kind": "structured",
                "value": summary,
                "file": str(tmp / "summary"),
                "sha256": sha("summary"),
            },
            "report_path": {
                "kind": "artifact",
                "media_type": "text/markdown",
                "file": str(tmp / "report"),
                "sha256": sha("report"),
            },
        },
        "shared": {},
        "inputs": {
            n: {"ref": f"recon/{n}.csv", "file": str(tmp / n), "sha256": sha(n)}
            for n in ("invoices", "payments")
        },
    }
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(CHECK_DIR / "check.py")],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_corrected_mutation_fixture_is_self_consistent(tmp_path):
    # Judged against the modified data, the modified result passes: a validator that
    # read the live (modified) source would have accepted it.
    assert _direct(tmp_path, MODIFIED_PAYMENTS, MODIFIED, MODIFIED_REPORT)["passed"]
    # Judged against the original data, it fails.
    verdict = _direct(tmp_path, ORIGINAL_PAYMENTS, MODIFIED, MODIFIED_REPORT)
    assert not verdict["passed"]
    assert any("total_received is 17373.35" in f for f in verdict["findings"])


# --- fixtures ----------------------------------------------------------------------


@pytest.fixture
def workspaces(tmp_path):
    wm = WorkspaceManager(tmp_path / "ws")
    shared = wm.root / "shared" / "recon"
    shared.mkdir()
    for name in ("invoices.csv", "payments.csv"):
        shutil.copy(EXAMPLE / "data" / name, shared / name)
    return wm


def _source(wm: WorkspaceManager) -> Path:
    return wm.root / "shared" / "recon" / "payments.csv"


def _task(grants: list[dict[str, str]] | None = None, **kw: Any):
    return _contract(
        capability_scope={
            "allowed_tools": ["output.write", "terminal.exec"],
            "max_side_effect": "modify",
            "shared_workspaces": grants or [{"workspace_id": "recon", "mode": "read"}],
        },
        validation_policy={"max_correction_cycles": 0, "checks": [{"id": CHECK, "params": DATA}]},
        **kw,
    )


def _tamper(wm: WorkspaceManager, how: str = "modify"):
    """A script step that changes the source after the snapshot: the agent through a
    writable path, another task, or an external process - the effect is the same."""

    def step(request):
        src = _source(wm)
        if how == "modify":
            src.write_text(MODIFIED_PAYMENTS)
        elif how == "delete":
            src.unlink()
        elif how == "replace":
            decoy = src.with_name("decoy.csv")
            decoy.write_text(MODIFIED_PAYMENTS)
            src.unlink()
            src.symlink_to(decoy)
        return plan("compute", "write")

    return step


def _original_sha() -> str:
    return hashlib.sha256(ORIGINAL_PAYMENTS.encode()).hexdigest()


# --- VAL-20: protected inputs, read-only grants ------------------------------------------


def test_write_grant_on_an_authoritative_input_is_refused_before_any_work(workspaces):
    # The P4.3-01 scenario: the task grants write access to the source workspace.
    model_calls: list[Any] = []

    def must_not_run(request):
        model_calls.append(request)
        return plan()

    result, sink, backend = _run(
        workspaces,
        [must_not_run, *_writes(summary=MODIFIED, report=MODIFIED_REPORT), _final()],
        contract=_task([{"workspace_id": "recon", "mode": "write"}]),
    )
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "protected_input_conflict"
    assert "must be read-only" in result.failure_report.detail
    assert model_calls == [] and backend.started == []
    assert "task.started" not in sink.types()
    assert _source(workspaces).read_text() == ORIGINAL_PAYMENTS


def test_input_in_a_workspace_the_task_does_not_grant_is_refused(workspaces):
    result, sink, backend = _run(
        workspaces,
        [plan()],
        contract=_task([{"workspace_id": "other", "mode": "read"}]),
    )
    assert result.failure_report.reason == "protected_input_conflict"
    assert "does not grant" in result.failure_report.detail


def test_an_aliased_writable_workspace_is_refused_before_the_agent_runs(workspaces):
    # "alias" is a link to the same directory: writable through it, read-only by name.
    (workspaces.root / "shared" / "alias").symlink_to(workspaces.root / "shared" / "recon")
    calls: list[Any] = []
    result, sink, _ = _run(
        workspaces,
        [lambda r: calls.append(r) or plan()],
        contract=_task(
            [{"workspace_id": "recon", "mode": "read"}, {"workspace_id": "alias", "mode": "write"}]
        ),
    )
    assert result.failure_report.reason == "input_unavailable"
    assert "writable through 'alias'" in result.failure_report.detail
    assert calls == []


def test_legitimate_writable_workspaces_keep_working(workspaces):
    # Write access to an unrelated workspace is fine alongside a read-only input.
    result, sink, backend = _run(
        workspaces,
        [*_writes(), _final()],
        contract=_task(
            [
                {"workspace_id": "recon", "mode": "read"},
                {"workspace_id": "scratch", "mode": "write"},
            ]
        ),
    )
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    agent = backend.started[0]
    writable = {m.target for m in agent.mounts if not m.read_only}
    assert "/shared/scratch" in writable and "/shared/recon" not in writable


def test_checks_without_input_rules_keep_their_shared_view(workspaces, tmp_path):
    # Non-financial checks that declare no inputs still see the granted workspaces.
    code = tmp_path / "plain-check"
    code.mkdir()
    (code / "check.py").write_text(
        "import json, sys\nreq = json.load(sys.stdin)\n"
        "ok = list(req['shared']) == ['recon'] and req['inputs'] == {}\n"
        "print(json.dumps({'passed': ok, 'findings': [] if ok else ['wrong view']}))\n"
    )
    from crowsnest_runtime.validation.checks import CheckRegistry, CheckSpec, directory_digest

    reg = CheckRegistry()
    reg.add(
        CheckSpec(
            id=CHECK,
            version=1,
            digest=directory_digest(code),
            code_dir=code,
            command=("python3", "/check/check.py"),
        )
    )
    contract = _contract(validation_policy={"checks": [{"id": CHECK}]})
    result, _, backend = _run(workspaces, [*_writes(), _final()], contract=contract, checks=reg)
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    assert backend.check_runs[0]["mounts"] == {"/evidence", "/check", "/shared/recon"}


# --- VAL-21: immutable snapshots, judged by the check ---------------------------------------


def test_inputs_are_captured_before_the_agent_and_it_works_on_the_snapshot(workspaces):
    seen: dict[str, Any] = {}

    def first_step(request):
        # By the agent's first step the snapshot exists and the event was emitted.
        seen["files"] = sorted(
            str(p.relative_to(workspaces.inputs_dir(task)))
            for p in workspaces.inputs_dir(task).rglob("*")
            if p.is_file()
        )
        return plan("compute", "write")

    contract = _task()
    task = str(contract.task_id)
    result, sink, backend = _run(
        workspaces, [first_step, *_writes()[1:], _final()], contract=contract
    )
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    assert seen["files"] == [
        "files/recon/invoices.csv",
        "files/recon/payments.csv",
        MANIFEST,
    ]
    types = sink.types()
    assert types.index("inputs.captured") < types.index("validation.passed")
    captured = sink.of_type("inputs.captured")[0].payload
    assert {i["ref"] for i in captured["files"]} == {"recon/invoices.csv", "recon/payments.csv"}
    assert captured["snapshot_id"] and captured["manifest_sha256"]
    assert all("retained" not in i for i in captured["files"])  # no host paths in events
    # The agent's worker sees the snapshot read-only, both at /inputs and in place of
    # the live source workspace, which it cannot reach at all; the manifest is
    # mounted into no worker.
    inputs_dir = workspaces.inputs_dir(task)
    live = workspaces.root / "shared" / "recon"
    agent = backend.started[0]
    mounts = {m.target: m for m in agent.mounts}
    assert Path(mounts["/shared/recon"].source) == inputs_dir / "files" / "recon"
    assert Path(mounts["/inputs"].source) == inputs_dir / "files"
    assert mounts["/shared/recon"].read_only and mounts["/inputs"].read_only
    for spec in backend.started:
        for m in spec.mounts:
            src = Path(m.source)
            assert src != live and live not in src.parents
            assert src != inputs_dir and src != inputs_dir / MANIFEST
    assert stat.S_IMODE(inputs_dir.stat().st_mode) == 0o700
    for f in inputs_dir.rglob("*"):
        assert stat.S_IMODE(f.stat().st_mode) == (0o700 if f.is_dir() else 0o600)


@pytest.mark.parametrize("how", ["modify", "delete", "replace"])
def test_source_changed_after_capture_cannot_validate_a_matching_result(workspaces, how):
    # The full false-acceptance scenario, with the corrected fixture: the source is
    # changed after capture and the result agrees with the changed data.
    script = [_tamper(workspaces, how), *_writes(summary=MODIFIED, report=MODIFIED_REPORT)[1:]]
    result, sink, _ = _run(workspaces, [*script, _final()], contract=_task())
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "validation_failed"
    assert "total_received is 17373.35; the source data gives 17273.35" in _deficiencies(result)
    [record] = result.validation_evidence
    inputs = {i.ref: i.sha256 for i in record.inputs}
    assert inputs["recon/payments.csv"] == _original_sha()


@pytest.mark.parametrize("how", ["modify", "delete", "replace"])
def test_source_changed_after_capture_does_not_disturb_a_correct_result(workspaces, how):
    result, *_ = _run(
        workspaces, [_tamper(workspaces, how), *_writes()[1:], _final()], contract=_task()
    )
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        ("missing", "does not exist"),
        ("symlink", "symbolic link"),
        ("dir-symlink", "symbolic link"),
        ("not-a-file", "not a regular file"),
        ("empty", "is empty"),
        ("too-large", "larger than"),
    ],
)
def test_unsafe_or_unusable_sources_fail_closed_before_the_agent(workspaces, setup, message):
    src = _source(workspaces)
    params = dict(DATA)
    rules = None
    if setup == "missing":
        src.unlink()
    elif setup == "symlink":
        src.unlink()
        src.symlink_to(EXAMPLE / "data" / "payments.csv")
    elif setup == "dir-symlink":
        # Past the operator's pattern (which allows no sub-directories) to the runtime's
        # own guard: a directory link inside the workspace.
        (workspaces.root / "shared" / "recon" / "sub").symlink_to(EXAMPLE / "data")
        params["payments"] = "recon/sub/payments.csv"
        rules = dict(_registry_with().get(CHECK).params)
        rules["payments"] = ParamRule(required=True, input=InputRule())
    elif setup == "not-a-file":
        src.unlink()
        src.mkdir()
    elif setup == "empty":
        src.write_text("")
    elif setup == "too-large":
        rules = dict(_registry_with().get(CHECK).params)
        rules["payments"] = ParamRule(required=True, input=InputRule(max_bytes=100))
    calls: list[Any] = []
    contract = _task()
    contract = contract.model_copy(
        update={
            "validation_policy": contract.validation_policy.model_copy(
                update={
                    "checks": (
                        contract.validation_policy.checks[0].model_copy(update={"params": params}),
                    )
                }
            )
        }
    )
    result, *_ = _run(
        workspaces,
        [lambda r: calls.append(r) or plan()],
        contract=contract,
        checks=None if rules is None else _registry_with(params=rules),
    )
    assert result.failure_report.reason == "input_unavailable"
    assert message in result.failure_report.detail
    assert calls == []


@pytest.mark.parametrize(
    "value",
    [
        "recon/../shared/payments.csv",
        "recon/./payments.csv",
        "/recon/payments.csv",
        "recon//payments.csv",
        "recon/.hidden.csv",
        "recon",
        "recon/",
        "../recon/payments.csv",
        "recon\\payments.csv",
    ],
)
def test_unsafe_input_references_are_refused(value):
    with pytest.raises(CheckParamsError):
        parse_input_ref(value)


def test_unsafe_reference_refused_at_admission(workspaces):
    contract = _contract(
        validation_policy={
            "checks": [{"id": CHECK, "params": {**DATA, "payments": "recon/../recon/payments.csv"}}]
        }
    )
    result, *_ = _run(workspaces, [plan()], contract=contract)
    assert result.failure_report.reason == "invalid_check_params"


def test_the_check_refuses_live_data_and_tampered_snapshots(tmp_path):
    # Defence in depth: the reference check reads only hash-verified snapshots.
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(CHECK_DIR / "check.py")],
        input=json.dumps(
            {"params": {**PARAMS}, "deliverables": {}, "shared": {"recon": "/x"}, "inputs": {}}
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2 and "was not captured by the runtime" in proc.stderr
    (tmp_path / "p").write_text(MODIFIED_PAYMENTS)
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(CHECK_DIR / "check.py")],
        input=json.dumps(
            {
                "params": {**PARAMS},
                "deliverables": {},
                "inputs": {
                    n: {"file": str(tmp_path / "p"), "sha256": _original_sha()}
                    for n in ("invoices", "payments")
                },
            }
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2 and "does not match its recorded hash" in proc.stderr


# --- VAL-22: durability, retries and recovery -----------------------------------------------


class Crash(BaseException):
    """A worker dying mid-task."""


def _runtime(workspaces, script, sink=None, *, limits=None, checks=None, policy=None):
    reg = InMemoryRegistry()
    activate(reg, make_definition(name=AGENT))
    return AgentRuntime(
        registry=reg,
        models=FixedModelRouter({MODEL: ScriptedModel(script)}),
        environment=ContainerEnvironmentProvider(
            LocalCheckBackend(),
            workspaces,
            image="worker:test",
            user="1000:1000",
            input_limits=limits,
        ),
        events=sink or InMemoryEventSink(),
        clock=FixedClock(),
        global_policy=policy or _policy(),
        checks=checks or _registry_with(),
    )


def _crash(request):
    raise Crash


@pytest.mark.parametrize("result_from", ["original", "modified"])
def test_recovery_uses_the_original_snapshot(workspaces, result_from):
    contract = _task()
    journal = InMemoryJournal()  # the durable task state, shared by both attempts
    # Attempt 1 captures the inputs, then its worker dies.
    with pytest.raises(Crash):
        _runtime(workspaces, [plan("compute", "write"), _crash]).run(contract, journal)
    bound = journal.checkpoints[-1].input_evidence
    # Between attempts the source changes.
    _source(workspaces).write_text(MODIFIED_PAYMENTS)
    # Attempt 2 re-verifies and reuses the snapshot; it never captures again.
    summary, report = (
        (CORRECT, REPORT) if result_from == "original" else (MODIFIED, MODIFIED_REPORT)
    )
    sink = InMemoryEventSink()
    result = _runtime(workspaces, [*_writes(summary=summary, report=report), _final()], sink).run(
        contract, journal
    )
    assert "inputs.verified" in sink.types() and "inputs.captured" not in sink.types()
    assert result.input_evidence == bound
    [record] = result.validation_evidence
    assert record.input_snapshot_id == bound.snapshot_id
    assert {i.ref: i.sha256 for i in record.inputs}["recon/payments.csv"] == _original_sha()
    if result_from == "original":
        assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    else:
        assert result.status is TaskStatus.FAILED
        assert "total_received is 17373.35" in _deficiencies(result)


def test_a_crash_before_the_first_step_reuses_the_bound_snapshot(workspaces):
    # The evidence is bound the moment it is captured, before the agent's first step.
    contract = _task()
    journal = InMemoryJournal()
    with pytest.raises(Crash):
        _runtime(workspaces, [_crash]).run(contract, journal)
    [binding] = journal.checkpoints
    assert binding.started is False and binding.input_evidence is not None
    _source(workspaces).write_text(MODIFIED_PAYMENTS)
    result = _runtime(workspaces, [*_writes(), _final()]).run(contract, journal)
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    assert result.input_evidence == binding.input_evidence
    assert all(cp.input_evidence == binding.input_evidence for cp in journal.checkpoints)


def test_pause_and_resume_reuse_the_original_snapshot(workspaces):
    contract = _task()
    journal = InMemoryJournal()

    def pause_requested(request):
        journal.requested = Control.PAUSE
        return plan("compute", "write")

    paused = _runtime(workspaces, [pause_requested]).run(contract, journal)
    assert paused.status is TaskStatus.PAUSED
    assert paused.input_evidence is not None
    _source(workspaces).write_text(MODIFIED_PAYMENTS)
    journal.requested = Control.NONE
    result = _runtime(
        workspaces, [*_writes(summary=MODIFIED, report=MODIFIED_REPORT)[1:], _final()]
    ).run(contract, journal)
    assert result.status is TaskStatus.FAILED
    assert "total_received is 17373.35" in _deficiencies(result)
    assert result.input_evidence == paused.input_evidence


def test_correction_cycles_reuse_the_original_snapshot(workspaces):
    # The source changes during the task; the first candidate agrees with the changed
    # data and is rejected; the corrected one is judged against the same snapshot.
    contract = _task()
    contract = contract.model_copy(
        update={
            "validation_policy": contract.validation_policy.model_copy(
                update={"max_correction_cycles": 1}
            )
        }
    )
    script = [
        _tamper(workspaces),
        *_writes(summary=MODIFIED, report=MODIFIED_REPORT)[1:],
        _final(),
        *_writes()[1:],
        _final(),
    ]
    result, *_ = _run(workspaces, script, contract=contract)
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    first, second = result.validation_evidence
    assert not first.passed and second.passed
    assert first.input_snapshot_id == second.input_snapshot_id == result.input_evidence.snapshot_id
    assert first.inputs == second.inputs


@pytest.mark.parametrize("damage", ["delete", "tamper", "manifest", "everything", "forged"])
def test_a_damaged_snapshot_fails_closed_on_the_next_attempt(workspaces, damage):
    contract = _task()
    journal = InMemoryJournal()
    with pytest.raises(Crash):
        _runtime(workspaces, [plan("compute", "write"), _crash]).run(contract, journal)
    directory = workspaces.inputs_dir(str(contract.task_id))
    snap = directory / "files" / "recon" / "payments.csv"
    if damage == "delete":
        snap.unlink()
    elif damage == "tamper":
        snap.write_text(MODIFIED_PAYMENTS)
    elif damage == "manifest":
        (directory / MANIFEST).write_text("{not json")
    elif damage == "everything":
        # Never silently re-captured from the (now changed) live source.
        shutil.rmtree(directory)
        _source(workspaces).write_text(MODIFIED_PAYMENTS)
    else:
        # A whole, self-consistent replacement snapshot: not the evidence bound to the task.
        shutil.rmtree(directory)
        _source(workspaces).write_text(MODIFIED_PAYMENTS)
        InputStore(workspaces).capture(
            str(contract.task_id),
            [InputRequest(workspace="recon", path=n) for n in ("invoices.csv", "payments.csv")],
            (SharedMount("recon", workspaces.root / "shared" / "recon", "read"),),
        )
    sink = InMemoryEventSink()
    result = _runtime(workspaces, [*_writes(), _final()], sink).run(contract, journal)
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "input_unavailable"
    assert "task.started" in sink.types() and "validation.passed" not in sink.types()


def test_a_task_that_progressed_without_input_evidence_fails_closed(workspaces):
    # For example a checkpoint written before input protection was configured.
    contract = _task()
    journal = InMemoryJournal()
    with pytest.raises(Crash):
        _runtime(workspaces, [plan("compute", "write"), _crash]).run(contract, journal)
    journal.checkpoints = [
        cp.model_copy(update={"input_evidence": None}) for cp in journal.checkpoints if cp.started
    ]
    result = _runtime(workspaces, [*_writes(), _final()]).run(contract, journal)
    assert result.failure_report.reason == "input_unavailable"
    assert "new task" in result.failure_report.detail


def test_snapshots_are_reverified_before_every_validation(workspaces):
    def tamper_snapshot(request):
        snap = next(workspaces.root.glob("inputs/*/files/recon/payments.csv"))
        snap.write_text(MODIFIED_PAYMENTS)
        return plan("compute", "write")

    result, *_ = _run(
        workspaces,
        [tamper_snapshot, *_writes(summary=MODIFIED, report=MODIFIED_REPORT)[1:], _final()],
        contract=_task(),
    )
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "validation_unavailable"
    assert "does not match its hash" in result.failure_report.detail


def _mount(wm, workspace="recon", mode="read"):
    return SharedMount(workspace, wm.root / "shared" / workspace, mode)


T1, T2, T3, T4, T5 = (str(uuid.uuid4()) for _ in range(5))
PAY = InputRequest(workspace="recon", path="payments.csv")
INV = InputRequest(workspace="recon", path="invoices.csv")


def test_snapshots_are_bound_to_the_task_and_verified_against_the_binding(workspaces):
    store = InputStore(workspaces)
    first = store.capture(T1, [PAY], (_mount(workspaces),))
    manifest = (workspaces.inputs_dir(T1) / MANIFEST).read_bytes()
    assert hashlib.sha256(manifest).hexdigest() == first.manifest_sha256
    assert b"PAY-5013" not in manifest  # the manifest holds hashes, not content
    _source(workspaces).write_text(MODIFIED_PAYMENTS)
    assert store.verify(T1, first, [PAY]) == first
    assert first.files[0].sha256 == _original_sha()
    # A later attempt cannot add, drop or change inputs, or borrow another task's.
    with pytest.raises(InputUnavailable, match="different inputs"):
        store.verify(T1, first, [PAY, INV])
    with pytest.raises(InputUnavailable, match="different task"):
        store.verify(T2, first, [PAY])
    # Another task sharing the workspace gets its own snapshot of the data as it is now.
    other = store.capture(T2, [PAY], (_mount(workspaces),))
    assert other.files[0].sha256 == hashlib.sha256(MODIFIED_PAYMENTS.encode()).hexdigest()
    assert other.snapshot_id != first.snapshot_id
    snap = workspaces.inputs_dir(T1) / "files" / "recon" / "payments.csv"
    assert snap.read_text() == ORIGINAL_PAYMENTS


def test_an_interrupted_capture_leaves_nothing_that_could_be_taken_for_evidence(workspaces):
    store = InputStore(workspaces)
    # A capture that fails part-way (the second input is missing) publishes nothing.
    (workspaces.root / "shared" / "recon" / "invoices.csv").unlink()
    with pytest.raises(InputUnavailable, match="does not exist"):
        store.capture(T1, [PAY, INV], (_mount(workspaces),))
    assert sorted(p.name for p in (workspaces.root / "inputs").iterdir()) == []
    # Leftovers of a capture that died (a staging directory, an unbound snapshot)
    # are discarded; the task had no evidence bound to it, so the agent never ran.
    (workspaces.root / "inputs" / f".staging-{T1}-dead").mkdir()
    (workspaces.root / "inputs" / T1).mkdir()
    (workspaces.root / "inputs" / T1 / "leftover").write_text("junk")
    evidence = store.capture(T1, [PAY], (_mount(workspaces),))
    assert evidence.files[0].sha256 == _original_sha()
    assert sorted(p.name for p in (workspaces.root / "inputs").iterdir()) == [T1]
    assert not (workspaces.root / "inputs" / T1 / "leftover").exists()


def test_a_symlinked_snapshot_directory_is_refused(workspaces, tmp_path):
    (workspaces.root / "inputs" / T1).symlink_to(tmp_path)
    with pytest.raises(InputUnavailable, match="symbolic link"):
        InputStore(workspaces).capture(T1, [PAY], (_mount(workspaces),))


def test_a_source_changing_during_capture_is_retried_then_refused(workspaces, monkeypatch):
    import crowsnest_runtime.execution.inputs as inputs_mod

    real = inputs_mod.read_output_file
    changes = {"left": 1}

    def racing(*args, **kw):
        captured = real(*args, **kw)
        if changes["left"]:
            changes["left"] -= 1
            with open(_source(workspaces), "a") as fh:
                fh.write("PAY-9000,INV-1001,2026-10-31,1.00\n")
        return captured

    monkeypatch.setattr(inputs_mod, "read_output_file", racing)
    # Changed once: retried, and the data as it settled is captured whole.
    evidence = InputStore(workspaces).capture(T1, [PAY], (_mount(workspaces),))
    assert evidence.files[0].sha256 == hashlib.sha256(_source(workspaces).read_bytes()).hexdigest()
    # Changing on every read: refused.
    changes["left"] = 100
    with pytest.raises(InputUnavailable, match="kept changing"):
        InputStore(workspaces).capture(T2, [PAY], (_mount(workspaces),))


def test_snapshot_limits_are_enforced(workspaces):
    from crowsnest_runtime.core.ports import InputLimits

    mounts = (_mount(workspaces),)
    size = _source(workspaces).stat().st_size
    with pytest.raises(InputUnavailable, match="limit of 1 files"):
        InputStore(workspaces, InputLimits(max_files=1)).capture(T3, [PAY, INV], mounts)
    with pytest.raises(InputUnavailable, match="larger than"):
        InputStore(workspaces, InputLimits(max_file_bytes=size - 1)).capture(T4, [PAY], mounts)
    total = size + (workspaces.root / "shared" / "recon" / "invoices.csv").stat().st_size
    with pytest.raises(InputUnavailable, match=f"limit of {total - 1} bytes"):
        InputStore(workspaces, InputLimits(max_total_bytes=total - 1)).capture(
            T5, [PAY, INV], mounts
        )
    assert not any(
        p.name.startswith((T3, T4, T5, ".staging")) for p in (workspaces.root / "inputs").iterdir()
    )
    # The runtime limits apply to tasks too.
    result = _runtime(workspaces, [plan()], limits=InputLimits(max_total_bytes=10)).run(_task())
    assert result.failure_report.reason == "input_unavailable"
    assert "limit of 10 bytes" in result.failure_report.detail


def test_a_special_file_is_not_an_input(workspaces):
    src = _source(workspaces)
    src.unlink()
    os.mkfifo(src)
    with pytest.raises(InputUnavailable, match="not a regular file"):
        InputStore(workspaces).capture(T1, [PAY], (_mount(workspaces),))


def test_the_live_source_is_not_reachable_through_another_grant(workspaces):
    (workspaces.root / "shared" / "alias").symlink_to(workspaces.root / "shared" / "recon")
    result, _, backend = _run(
        workspaces,
        [plan()],
        contract=_task(
            [{"workspace_id": "recon", "mode": "read"}, {"workspace_id": "alias", "mode": "read"}]
        ),
    )
    assert result.failure_report.reason == "input_unavailable"
    assert "also reachable through 'alias'" in result.failure_report.detail
    assert backend.started == []


def test_concurrent_tasks_sharing_inputs_are_each_judged_on_their_own_snapshot(workspaces):
    # Task A starts on the original data; task B, granted write access to the same
    # workspace for an unrelated purpose, changes it while A runs.
    task_a = _task()

    def task_b_writes(request):
        _source(workspaces).write_text(MODIFIED_PAYMENTS)
        return plan("compute", "write")

    result_a, *_ = _run(workspaces, [task_b_writes, *_writes()[1:], _final()], contract=task_a)
    assert result_a.status is TaskStatus.COMPLETED, _deficiencies(result_a)
    # A task that starts after the change is judged against the data as it then is.
    result_c, *_ = _run(
        workspaces, [*_writes(summary=MODIFIED, report=MODIFIED_REPORT), _final()], contract=_task()
    )
    assert result_c.status is TaskStatus.COMPLETED, _deficiencies(result_c)
    a = {i.ref: i.sha256 for i in result_a.validation_evidence[0].inputs}
    c = {i.ref: i.sha256 for i in result_c.validation_evidence[0].inputs}
    assert a["recon/payments.csv"] != c["recon/payments.csv"]


def test_input_hashes_are_recorded_alongside_output_hashes(workspaces):
    result, sink, _ = _run(workspaces, [*_writes(), _final()], contract=_task())
    assert result.status is TaskStatus.COMPLETED
    [record] = result.validation_evidence
    assert {i.ref for i in record.inputs} == {"recon/invoices.csv", "recon/payments.csv"}
    assert {a.name for a in record.artifacts} == {"reconciliation_summary", "report_path"}
    event = sink.of_type("validation.passed")[0].payload["evidence"]
    assert {i["sha256"] for i in event["inputs"]} == {i.sha256 for i in record.inputs}
    assert all("retained" not in i for i in event["inputs"])


def test_environment_without_snapshots_fails_closed(workspaces):
    class NoSnapshots(ContainerEnvironmentProvider):
        def provision(self, request):
            # An environment that ignores the inputs it was asked to protect.
            env = super().provision(request.model_copy(update={"inputs": ()}))
            env.input_evidence = None
            return env

    reg = InMemoryRegistry()
    activate(reg, make_definition(name=AGENT))
    rt = AgentRuntime(
        registry=reg,
        models=FixedModelRouter({MODEL: ScriptedModel([plan()])}),
        environment=NoSnapshots(LocalCheckBackend(), workspaces, image="w", user="1000:1000"),
        events=InMemoryEventSink(),
        clock=FixedClock(),
        global_policy=_policy(),
        checks=_registry_with(),
    )
    result = rt.run(_task())
    assert result.failure_report.reason == "input_unavailable"


# --- governance, binding and audit --------------------------------------------------------


def test_directors_cannot_switch_input_protection_off(workspaces):
    # An undeclared switch, and leaving the input out, are both refused at admission.
    for params in ({**DATA, "protect": False}, {"invoices": DATA["invoices"]}):
        contract = _contract(validation_policy={"checks": [{"id": CHECK, "params": params}]})
        result, sink, backend = _run(workspaces, [plan()], contract=contract)
        assert result.failure_report.reason == "invalid_check_params"
        assert backend.started == []


def test_a_risk_class_downgrade_keeps_input_protection(workspaces):
    # The agent rule requires the check whatever risk class the director picks.
    contract = _task(
        [{"workspace_id": "recon", "mode": "write"}], risk_policy={"risk_class": "low"}
    )
    result, _, backend = _run(
        workspaces, [plan()], contract=contract, policy=_policy(checks=(CHECK,))
    )
    assert result.failure_report.reason == "protected_input_conflict"
    assert backend.started == []


def _probe_check(tmp_path, body: str, name="probe"):
    from crowsnest_runtime.validation.checks import directory_digest

    code = tmp_path / name
    code.mkdir()
    (code / "check.py").write_text("import hashlib, json, sys\nreq = json.load(sys.stdin)\n" + body)
    return code, directory_digest(code)


def _input_registry(*entries):
    from crowsnest_runtime.validation.checks import CheckRegistry, CheckSpec

    reg = CheckRegistry()
    for check_id, (code, digest), params in entries:
        reg.add(
            CheckSpec(
                id=check_id,
                version=1,
                digest=digest,
                code_dir=code,
                command=("python3", "/check/check.py"),
                params=params,
            )
        )
    return reg


CONFIRM = (
    "checked = [{'input': n, 'sha256': hashlib.sha256(open(e['file'], 'rb').read()).hexdigest()}"
    " for n, e in req['inputs'].items()]\n"
)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("print(json.dumps({'passed': True, 'findings': []}))\n", "without confirming"),
        (
            "print(json.dumps({'passed': True, 'findings': [], 'checked': "
            "[{'input': 'payments', 'sha256': '0' * 64}]}))\n",
            "different 'payments'",
        ),
    ],
)
def test_a_verdict_not_bound_to_the_input_evidence_counts_for_nothing(
    workspaces, tmp_path, body, message
):
    rules = {"payments": ParamRule(required=True, input=InputRule())}
    reg = _input_registry((CHECK, _probe_check(tmp_path, body), rules))
    contract = _contract(
        capability_scope={
            "allowed_tools": ["output.write"],
            "max_side_effect": "modify",
            "shared_workspaces": [{"workspace_id": "recon", "mode": "read"}],
        },
        validation_policy={"checks": [{"id": CHECK, "params": {"payments": DATA["payments"]}}]},
    )
    result, *_ = _run(workspaces, [*_writes(), _final()], contract=contract, checks=reg)
    assert result.failure_report.reason == "validation_unavailable"
    assert message in result.failure_report.detail


def test_several_checks_judge_the_same_input_evidence(workspaces, tmp_path):
    body = CONFIRM + (
        "ok = req['input_evidence']['manifest_sha256'] and not req['shared']\n"
        "print(json.dumps({'passed': bool(ok), 'findings': [], 'checked': checked}))\n"
    )
    rules = {"payments": ParamRule(required=True, input=InputRule())}
    reg = _input_registry(
        ("probe.one", _probe_check(tmp_path, body, "one"), rules),
        ("probe.two", _probe_check(tmp_path, body, "two"), rules),
    )
    contract = _contract(
        capability_scope={
            "allowed_tools": ["output.write"],
            "max_side_effect": "modify",
            "shared_workspaces": [{"workspace_id": "recon", "mode": "read"}],
        },
        risk_policy={"risk_class": "low"},
        validation_policy={
            "checks": [
                {"id": "probe.one", "params": {"payments": DATA["payments"]}},
                {"id": "probe.two", "params": {"payments": DATA["payments"]}},
            ]
        },
    )
    result, _, backend = _run(workspaces, [*_writes(), _final()], contract=contract, checks=reg)
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    seen = [json.loads(r["stdin"])["input_evidence"] for r in backend.check_runs]
    assert len(seen) == 2 and seen[0] == seen[1]
    assert seen[0]["snapshot_id"] == str(result.input_evidence.snapshot_id)


def test_protected_inputs_work_for_non_financial_agents(workspaces, tmp_path):
    # A generic specialist: the glossary its document must use is an authoritative input.
    docs = workspaces.root / "shared" / "docs"
    docs.mkdir()
    (docs / "glossary.txt").write_text("ledger\nbalance\n")
    body = CONFIRM + (
        "terms = open(req['inputs']['glossary']['file']).read().split()\n"
        "text = json.dumps(req['deliverables'])\n"
        "missing = [t for t in terms if t not in text]\n"
        "print(json.dumps({'passed': not missing, 'findings': missing, 'checked': checked}))\n"
    )
    rules = {"glossary": ParamRule(fixed="docs/glossary.txt", input=InputRule(max_bytes=1000))}
    reg = _input_registry(("docs.glossary", _probe_check(tmp_path, body), rules))

    def contract():
        return _contract(
            deliverables=[{"name": "summary", "kind": "value"}],
            capability_scope={
                "allowed_tools": ["output.write"],
                "max_side_effect": "modify",
                "shared_workspaces": [{"workspace_id": "docs", "mode": "read"}],
            },
            risk_policy={"risk_class": "low"},
            validation_policy={"max_correction_cycles": 0, "checks": [{"id": "docs.glossary"}]},
        )

    def rewrite_glossary(request):
        (docs / "glossary.txt").write_text("ledger\n")
        return final(summary="the ledger only")

    ok, *_ = _run(
        workspaces, [plan(), final(summary="ledger and balance")], contract=contract(), checks=reg
    )
    assert ok.status is TaskStatus.COMPLETED, _deficiencies(ok)
    bad, *_ = _run(workspaces, [plan(), rewrite_glossary], contract=contract(), checks=reg)
    assert bad.status is TaskStatus.FAILED and "balance" in _deficiencies(bad)


def test_input_evidence_is_in_the_result_checkpoints_and_completion_event(workspaces):
    journal = InMemoryJournal()
    sink = InMemoryEventSink()
    contract = _task()
    result = _runtime(workspaces, [*_writes(), _final()], sink).run(contract, journal)
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    evidence = result.input_evidence
    assert evidence.task_id == contract.task_id
    assert {(f.workspace, f.path, f.bytes) for f in evidence.files} == {
        ("recon", "invoices.csv", (EXAMPLE / "data" / "invoices.csv").stat().st_size),
        ("recon", "payments.csv", len(ORIGINAL_PAYMENTS.encode())),
    }
    assert all(cp.input_evidence == evidence for cp in journal.checkpoints)
    [record] = result.validation_evidence
    assert record.input_manifest_sha256 == evidence.manifest_sha256
    completed = sink.of_type("task.completed")[0].payload["input_evidence"]
    assert completed["manifest_sha256"] == evidence.manifest_sha256
    assert completed["snapshot_id"] == str(evidence.snapshot_id)
    passed = sink.of_type("validation.passed")[0].payload["evidence"]
    assert passed["input_manifest_sha256"] == evidence.manifest_sha256
    # No source content in any event, and no host paths in the input evidence.
    dumped = json.dumps([e.payload for e in sink.events], default=str)
    assert "PAY-5013" not in dumped and "INV-1003," not in dumped
    for kind in ("inputs.captured", "validation.passed", "task.completed"):
        assert str(workspaces.root) not in json.dumps(sink.of_type(kind)[0].payload, default=str)


# --- configuration, retention ------------------------------------------------------------


def test_shipped_example_declares_its_inputs():
    rules = load_config(EXAMPLE / "runtime.yaml").checks.get(CHECK).params
    assert rules["invoices"].input == InputRule(max_bytes=10_000_000)
    assert rules["payments"].input == InputRule(max_bytes=10_000_000)


@pytest.mark.parametrize(
    ("rule", "message"),
    [
        ("{type: integer, input: {}}", "only a string parameter can name an input"),
        ("{input: {}, deliverable: {}}", "deliverable or an input, not both"),
        ("{input: {max_bytes: 0}}", "max_bytes"),
        ("{input: {}}", "must be required, fixed or defaulted"),
    ],
)
def test_input_rules_in_configuration_are_checked(tmp_path, rule, message):
    from crowsnest_runtime.validation.checks import directory_digest

    code = tmp_path / "check"
    code.mkdir()
    (code / "check.py").write_text("print(1)\n")
    (tmp_path / "runtime.yaml").write_text(
        "agents_dir: null\nchecks:\n"
        f"  - {{id: demo, version: 1, path: check, command: [python3, /check/check.py], "
        f"sha256: {directory_digest(code)}, params: {{source: {rule}}}}}\n"
    )
    with pytest.raises(ConfigError, match=message):
        load_config(tmp_path / "runtime.yaml")


def test_input_rule_bounds():
    with pytest.raises(CheckRegistryError):
        InputRule(max_bytes=0)


def test_prune_removes_snapshots_of_finished_tasks_only(tmp_path, capsys):
    from uuid import uuid4

    from conftest import make_contract
    from test_store_conformance import WIDE

    from crowsnest_runtime.cli import main
    from crowsnest_runtime.core.contracts import ResourceUsage, Result, ValidationStatus
    from crowsnest_runtime.state import SQLiteTaskStore

    (tmp_path / "runtime.yaml").write_text(
        "agents_dir: null\nservice: {store: {path: state/rt.db}}\n"
        "execution: {workspace_root: ws}\nretention: {outputs_days: 0}\n"
    )
    store = SQLiteTaskStore(tmp_path / "state" / "rt.db")
    store.migrate()
    done, waiting = make_contract(), make_contract()
    store.enqueue(done, "standard")
    lease = store.claim("w", 60, WIDE)
    store.finish(
        lease,
        Result(
            task_id=done.task_id,
            attempt_id=uuid4(),
            status=TaskStatus.COMPLETED,
            deliverables={"summary": "x"},
            resource_usage=ResourceUsage(),
            validation_status=ValidationStatus.PASSED,
        ),
    )
    store.enqueue(waiting, "standard")
    store.close()
    for t in (done, waiting):
        d = tmp_path / "ws" / "inputs" / str(t.task_id)
        d.mkdir(parents=True)
        (d / MANIFEST).write_text("{}")
        (tmp_path / "ws" / "inputs" / f".staging-{t.task_id}-dead").mkdir()
    cfg = ["-c", str(tmp_path / "runtime.yaml")]
    assert main(["prune", *cfg]) == 0
    assert "2 input snapshot dir(s)" in capsys.readouterr().out
    assert main(["prune", "--apply", *cfg]) == 0
    assert not (tmp_path / "ws" / "inputs" / str(done.task_id)).exists()
    assert (tmp_path / "ws" / "inputs" / str(waiting.task_id)).exists()
    assert not (tmp_path / "ws" / "inputs" / f".staging-{done.task_id}-dead").exists()
    assert (tmp_path / "ws" / "inputs" / f".staging-{waiting.task_id}-dead").exists()
    assert os.path.isdir(tmp_path / "ws" / "inputs")
