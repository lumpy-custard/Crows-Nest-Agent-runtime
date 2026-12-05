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
from pathlib import Path
from typing import Any

import pytest
from conftest import MODEL, FixedClock, activate, make_definition, plan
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


def test_inputs_are_captured_before_the_agent_and_kept_out_of_its_reach(workspaces):
    seen: dict[str, Any] = {}

    def first_step(request):
        # By the agent's first step the snapshot exists and the event was emitted.
        seen["snapshots"] = sorted(p.name for p in workspaces.inputs_dir(task).iterdir())
        return plan("compute", "write")

    contract = _task()
    task = str(contract.task_id)
    result, sink, backend = _run(
        workspaces, [first_step, *_writes()[1:], _final()], contract=contract
    )
    assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    assert MANIFEST in seen["snapshots"] and len(seen["snapshots"]) == 3
    assert sink.types().index("inputs.captured") < sink.types().index("validation.passed")
    captured = sink.of_type("inputs.captured")[0].payload["inputs"]
    assert {i["ref"] for i in captured} == {"recon/invoices.csv", "recon/payments.csv"}
    assert all("retained" not in i for i in captured)  # no host paths in events
    # No agent worker mounts the snapshots; snapshots are private to the runtime.
    inputs_dir = workspaces.inputs_dir(task)
    for spec in backend.started:
        if spec.labels.get("io.crowsnest.runtime.role") == "check":
            continue
        for m in spec.mounts:
            assert inputs_dir != Path(m.source) and inputs_dir not in Path(m.source).parents
    assert stat.S_IMODE(inputs_dir.stat().st_mode) == 0o700
    for f in inputs_dir.iterdir():
        assert stat.S_IMODE(f.stat().st_mode) == 0o600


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


def _runtime(workspaces, script, sink=None):
    reg = InMemoryRegistry()
    activate(reg, make_definition(name=AGENT))
    return AgentRuntime(
        registry=reg,
        models=FixedModelRouter({MODEL: ScriptedModel(script)}),
        environment=ContainerEnvironmentProvider(
            LocalCheckBackend(), workspaces, image="worker:test", user="1000:1000"
        ),
        events=sink or InMemoryEventSink(),
        clock=FixedClock(),
        global_policy=_policy(),
        checks=_registry_with(),
    )


def _crash(request):
    raise Crash


@pytest.mark.parametrize("result_from", ["original", "modified"])
def test_recovery_uses_the_original_snapshot(workspaces, result_from):
    contract = _task()
    # Attempt 1 captures the inputs, then its worker dies.
    with pytest.raises(Crash):
        _runtime(workspaces, [plan("compute", "write"), _crash]).run(contract)
    # Between attempts the source changes.
    _source(workspaces).write_text(MODIFIED_PAYMENTS)
    # Attempt 2 re-verifies and reuses the snapshot; it never captures again.
    summary, report = (
        (CORRECT, REPORT) if result_from == "original" else (MODIFIED, MODIFIED_REPORT)
    )
    sink = InMemoryEventSink()
    result = _runtime(workspaces, [*_writes(summary=summary, report=report), _final()], sink).run(
        contract
    )
    [record] = result.validation_evidence
    assert {i.ref: i.sha256 for i in record.inputs}["recon/payments.csv"] == _original_sha()
    if result_from == "original":
        assert result.status is TaskStatus.COMPLETED, _deficiencies(result)
    else:
        assert result.status is TaskStatus.FAILED
        assert "total_received is 17373.35" in _deficiencies(result)


@pytest.mark.parametrize("damage", ["delete", "tamper", "manifest"])
def test_a_damaged_snapshot_fails_closed_on_the_next_attempt(workspaces, damage):
    contract = _task()
    with pytest.raises(Crash):
        _runtime(workspaces, [plan("compute", "write"), _crash]).run(contract)
    directory = workspaces.inputs_dir(str(contract.task_id))
    snap = next(p for p in directory.iterdir() if p.name != MANIFEST)
    if damage == "delete":
        snap.unlink()
    elif damage == "tamper":
        snap.chmod(0o600)
        snap.write_text("forged\n")
    else:
        (directory / MANIFEST).write_text("{not json")
    result = _runtime(workspaces, [*_writes(), _final()]).run(contract)
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "input_unavailable"


def _store_request(store, wm, task, requests, shared=None):
    return store.snapshot(
        task, requests, shared or (SharedMount("recon", wm.root / "shared" / "recon", "read"),)
    )


def test_snapshots_are_bound_to_the_task_and_never_recaptured(workspaces):
    store = InputStore(workspaces)
    reqs = [InputRequest(workspace="recon", path="payments.csv")]
    first = _store_request(store, workspaces, "task-1", reqs)
    _source(workspaces).write_text(MODIFIED_PAYMENTS)
    again = _store_request(store, workspaces, "task-1", reqs)
    assert again == first and first[0].sha256 == _original_sha()
    # A later attempt cannot add, drop or change inputs.
    with pytest.raises(InputUnavailable, match="different inputs"):
        _store_request(
            store,
            workspaces,
            "task-1",
            [*reqs, InputRequest(workspace="recon", path="invoices.csv")],
        )
    # Another task sharing the workspace gets its own snapshot of the data as it is now.
    other = _store_request(store, workspaces, "task-2", reqs)
    assert other[0].sha256 == hashlib.sha256(MODIFIED_PAYMENTS.encode()).hexdigest()
    assert (workspaces.inputs_dir("task-1") / first[0].file).read_text() == ORIGINAL_PAYMENTS


def test_an_interrupted_capture_is_taken_again(workspaces):
    # A capture that died before its manifest was written: the agent never ran.
    store = InputStore(workspaces)
    partial = workspaces.root / "inputs" / "task-1"
    partial.mkdir()
    (partial / "leftover").write_text("junk")
    records = _store_request(
        store, workspaces, "task-1", [InputRequest(workspace="recon", path="payments.csv")]
    )
    assert records[0].sha256 == _original_sha()
    assert not (partial / "leftover").exists()


def test_a_symlinked_snapshot_directory_is_refused(workspaces, tmp_path):
    (workspaces.root / "inputs" / "task-1").symlink_to(tmp_path)
    with pytest.raises(InputUnavailable, match="symbolic link"):
        _store_request(
            InputStore(workspaces),
            workspaces,
            "task-1",
            [InputRequest(workspace="recon", path="payments.csv")],
        )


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
            env = super().provision(request)

            class Wrapped:
                def __getattr__(self, name):
                    if name == "snapshot_inputs":
                        raise AttributeError(name)
                    return getattr(env, name)

            return Wrapped()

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
    cfg = ["-c", str(tmp_path / "runtime.yaml")]
    assert main(["prune", *cfg]) == 0
    assert "1 input snapshot dir(s)" in capsys.readouterr().out
    assert main(["prune", "--apply", *cfg]) == 0
    assert not (tmp_path / "ws" / "inputs" / str(done.task_id)).exists()
    assert (tmp_path / "ws" / "inputs" / str(waiting.task_id)).exists()
    assert os.path.isdir(tmp_path / "ws" / "inputs")
