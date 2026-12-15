"""Worker daemon lifecycle and operational resilience (DEP-PR-06, ADR-48).

The worker daemon can crash, restart, disappear or be replaced. The runtime must:

* report it in readiness, and claim and admit no task meanwhile;
* defer, never fail, an attempt the daemon outage stopped before anything uncertain
  happened, and resume it automatically when the same daemon is back;
* never repeat a command whose outcome the outage made unknown;
* never classify a failure by the command's own output (the agent controls it).

Synthetic data only. Real-daemon evidence: ``tools/daemon_lifecycle_check.py``.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import pytest
from conftest import MODEL, FixedClock, activate, call, final, make_contract, make_definition, plan
from test_store_conformance import ManualClock

from crowsnest_runtime import AgentRuntime, CapabilityScope, InMemoryRegistry, SideEffectLevel
from crowsnest_runtime.adapters.models import FixedModelRouter, ScriptedModel
from crowsnest_runtime.core.contracts import ActionOutcome, TaskStatus
from crowsnest_runtime.core.journal import LeaseLost
from crowsnest_runtime.core.ports import CheckRun, EnvironmentRequest, EnvironmentUnavailable
from crowsnest_runtime.execution import ContainerEnvironmentProvider, WorkspaceManager
from crowsnest_runtime.execution.docker import DockerBackend
from crowsnest_runtime.execution.fake import FakeBackend
from crowsnest_runtime.execution.health import ExecutionHealth
from crowsnest_runtime.execution.spec import (
    DaemonIdentity,
    DaemonMismatch,
    DaemonUnavailable,
    ExecResult,
    WorkerHandle,
    WorkerInterrupted,
    WorkerLost,
)
from crowsnest_runtime.integration.intake import (
    TASK_REQUESTED,
    Delivery,
    DeliveryHandler,
    IntakeConfig,
)
from crowsnest_runtime.integration.metrics import render
from crowsnest_runtime.service import ExecutionService, ServiceSettings
from crowsnest_runtime.state import Capacity, SQLiteTaskStore

ROOT = Path(__file__).resolve().parents[1]

# --- a controllable daemon --------------------------------------------------------------


class FlakyDaemon(FakeBackend):
    """A fake worker daemon that can go down, come back, be replaced, or lose or
    interrupt a worker. Commands append to ``self.commands`` only if they ran."""

    def __init__(self) -> None:
        super().__init__(lambda argv: ExecResult(exit_code=0, stdout="ok"))
        self.up = True
        self.daemon_id = "ENGINE-A"
        self.rootless = True
        self.exec_fault: str | None = None

    def _require(self) -> None:
        if not self.up:
            raise DaemonUnavailable("cannot reach the worker Docker daemon: connection refused")

    def daemon_identity(self) -> DaemonIdentity:
        self._require()
        return DaemonIdentity(daemon_id=self.daemon_id, rootless=self.rootless)

    def start(self, spec):
        self._require()
        return super().start(spec)

    def reap(self, task_id: str) -> list[str]:
        self._require()
        return super().reap(task_id)

    def exec(self, handle: WorkerHandle, argv, **kw) -> ExecResult:
        self._require()
        fault, self.exec_fault = self.exec_fault, None
        if fault == "lost":
            raise WorkerLost(f"worker {handle.name} is not running; the command was not sent")
        if fault == "interrupted":
            self.commands.append(list(argv))  # it started...
            raise WorkerInterrupted(f"worker {handle.name} stopped while the command ran")
        return super().exec(handle, argv, **kw)


SCOPE = CapabilityScope(
    allowed_tools=frozenset({"terminal.exec"}), max_side_effect=SideEffectLevel.MODIFY
)


class _StoreSink:
    def __init__(self, store) -> None:
        self.store = store

    def emit(self, event) -> None:
        self.store.append_event(event)


@pytest.fixture
def daemon() -> FlakyDaemon:
    return FlakyDaemon()


@pytest.fixture
def world(tmp_path, daemon):
    """A store, a provider on the flaky daemon, and a factory for workers."""
    store = SQLiteTaskStore(tmp_path / "state.db", clock=ManualClock())
    store.migrate()
    registry = InMemoryRegistry()
    activate(registry, make_definition())
    provider = ContainerEnvironmentProvider(
        daemon, WorkspaceManager(tmp_path / "ws"), image="w:t", daemon="rootless"
    )
    settings = ServiceSettings(lease_seconds=60, max_attempts=3, capacity=Capacity(4, 0))

    def worker(script: list, *, gate=None, probe=None) -> ExecutionService:
        runtime = AgentRuntime(
            registry=registry,
            models=FixedModelRouter({MODEL: ScriptedModel(script)}),
            environment=provider,
            events=_StoreSink(store),
            clock=FixedClock(),
        )
        svc = ExecutionService(
            store, runtime, settings=settings, worker_id="w", execution_available=gate
        )
        # As `serve` wires it: a deferral re-probes the daemon before refunding.
        svc.execution_probe = probe or (lambda: ExecutionHealth(provider).probe().available)
        return svc

    worker.store = store  # type: ignore[attr-defined]
    worker.provider = provider  # type: ignore[attr-defined]
    yield worker
    store.close()


def _submit(world) -> Any:
    contract = make_contract(capability_scope=SCOPE)
    world.store.enqueue(contract, "standard")
    return contract


def _types(world, task_id) -> list[str]:
    return [e.event_type for e in world.store.events(task_id)]


# --- readiness ----------------------------------------------------------------------------


def test_readiness_follows_the_daemon_and_recovers_on_its_own(world, daemon):
    health = ExecutionHealth(world.provider, interval_s=1, max_age_s=5)
    assert health.status().state == "unchecked" and not health.available()
    assert health.probe().state == "ready" and health.available()
    assert health.status().daemon_id == "ENGINE-A" and health.status().daemon_mode == "rootless"
    daemon.up = False  # crash, restart in progress, or a missing socket
    assert health.probe().state == "unavailable" and not health.available()
    daemon.up = True  # the same daemon is back: ready again, no operator action
    assert health.probe().state == "ready"
    assert health.transitions == 3


def test_a_replaced_or_redirected_daemon_stays_unready_until_an_operator_acts(world, daemon):
    health = ExecutionHealth(world.provider, interval_s=1, max_age_s=5)
    health.probe()
    daemon.daemon_id = "ENGINE-B"  # replaced, or the socket now leads elsewhere
    assert health.probe().state == "mismatch"
    daemon.up = False
    assert health.probe().state == "unavailable"
    daemon.up = True  # back, but still not the daemon this runtime is bound to
    assert health.probe().state == "mismatch"
    daemon.daemon_id = "ENGINE-A"
    assert health.probe().state == "ready"


def test_a_wrongly_declared_daemon_is_a_mismatch(world, daemon):
    daemon.rootless = False
    status = ExecutionHealth(world.provider).probe()
    assert status.state == "mismatch" and "root on the host" in status.detail


def test_a_stale_verdict_is_never_trusted(world):
    now = [0.0]
    health = ExecutionHealth(world.provider, interval_s=1, max_age_s=5, monotonic=lambda: now[0])
    health.probe()
    now[0] = 4.9
    assert health.available()
    now[0] = 5.1  # the probe thread stopped or hung
    status = health.status()
    assert status.state == "unavailable" and "no execution probe" in status.detail


def test_the_probe_thread_tracks_transitions(world, daemon):
    health = ExecutionHealth(world.provider, interval_s=0.05, max_age_s=1)
    health.start()
    try:
        assert health.available()
        daemon.up = False
        _wait(lambda: health.status().state == "unavailable")
        daemon.up = True
        _wait(lambda: health.available())
    finally:
        health.stop()


# --- admission and claiming ----------------------------------------------------------


def test_no_task_is_claimed_while_execution_is_unavailable(world, daemon):
    health = ExecutionHealth(world.provider, interval_s=1, max_age_s=60)
    daemon.up = False
    health.probe()
    contract = _submit(world)
    svc = world([plan(), final(summary="done")], gate=health.available)
    assert svc.run_next() is None
    record = world.store.get(contract.task_id)
    assert record.status is TaskStatus.QUEUED and record.attempts == 0
    daemon.up = True
    health.probe()
    done = svc.run_next()
    assert done is not None and done.status is TaskStatus.COMPLETED


def test_the_intake_refuses_new_tasks_while_execution_is_unavailable(world, daemon):
    health = ExecutionHealth(world.provider, interval_s=1, max_age_s=60)
    handler = DeliveryHandler(
        world.store,
        IntakeConfig(directors={"interface-agent-penny": "penny"}),
        execution=health.status,
    )

    def deliver():
        return handler.handle(
            Delivery(
                event_id=str(uuid.uuid4()),
                event_type=TASK_REQUESTED,
                source_service="interface-agent-penny",
                payload={"contract": json.loads(make_contract().model_dump_json())},
            )
        )

    daemon.up = False
    health.probe()
    out = deliver()
    assert out.outcome == "rejected" and out.detail.startswith("execution_unavailable:")
    assert world.store.list_tasks() == []
    daemon.up = True
    health.probe()
    assert deliver().outcome == "accepted"
    assert len(world.store.list_tasks()) == 1


def test_disabled_intake_is_reported_before_execution(world, daemon):
    health = ExecutionHealth(world.provider)
    daemon.up = False
    health.probe()
    handler = DeliveryHandler(
        world.store,
        IntakeConfig(directors={"interface-agent-penny": "penny"}, accept_tasks=False),
        execution=health.status,
    )
    out = handler.handle(
        Delivery(
            event_id=str(uuid.uuid4()),
            event_type=TASK_REQUESTED,
            source_service="interface-agent-penny",
            payload={"contract": json.loads(make_contract().model_dump_json())},
        )
    )
    assert out.detail == "task intake is disabled by the operator"


# --- deferral: nothing uncertain happened -------------------------------------------------


def test_an_outage_at_provisioning_defers_the_attempt_and_it_resumes(world, daemon):
    contract = _submit(world)
    daemon.up = False  # went down between the readiness probe and the claim
    svc = world([plan(), final(summary="done")])
    assert svc.run_next() is None
    record = world.store.get(contract.task_id)
    assert record.status is TaskStatus.QUEUED
    assert record.status_reason == "execution_unavailable"
    assert record.attempts == 0  # not counted: the re-probe confirmed the outage
    assert "attempt.deferred" in _types(world, contract.task_id)
    assert "task.failed" not in _types(world, contract.task_id)
    assert svc.deferred == 1
    daemon.up = True
    done = svc.run_next()
    assert done is not None and done.status is TaskStatus.COMPLETED


def test_a_command_the_runtime_confirmed_was_not_sent_is_retried_once(world, daemon):
    contract = _submit(world)
    cmd = "echo line >> /out/log"
    script = [
        plan("append"),
        call("terminal.exec", command=cmd),
        call("terminal.exec", command=cmd),  # the agent retries after seeing "not executed"
        final(summary="done"),
    ]
    svc = world(script)
    daemon.exec_fault = "lost"  # the worker died with the daemon; checked before sending
    assert svc.run_next() is None
    assert world.store.get(contract.task_id).status is TaskStatus.QUEUED
    [first] = world.store.actions(contract.task_id)
    assert first.record.outcome is ActionOutcome.FAILED
    assert first.record.detail.startswith("not executed")
    done = svc.run_next()
    assert done is not None and done.status is TaskStatus.COMPLETED
    ran = [c for c in daemon.commands if cmd in " ".join(c)]
    assert len(ran) == 1  # exactly once, on the new worker


def test_a_command_the_outage_interrupted_is_never_repeated(world, daemon):
    contract = _submit(world)
    cmd = "echo line >> /out/log"
    svc = world([plan("append"), call("terminal.exec", command=cmd), final(summary="x")])
    daemon.exec_fault = "interrupted"
    record = svc.run_next()
    assert record is not None and record.status is TaskStatus.PAUSED
    assert record.status_reason == "uncertain_side_effect"
    [action] = world.store.actions(contract.task_id)
    assert action.record.outcome is ActionOutcome.UNKNOWN
    assert svc.run_next() is None  # a paused task is not claimed
    assert len([c for c in daemon.commands if cmd in " ".join(c)]) == 1
    assert svc.deferred == 0


def test_a_deferral_with_a_healthy_daemon_counts_and_is_bounded(world, daemon):
    """A worker that keeps dying while the daemon is fine (a broken image, say)
    must not loop for ever: the attempt counts, and at max_attempts a person looks."""
    contract = _submit(world)
    for n in range(1, 4):
        daemon.exec_fault = "lost"
        svc = world([plan("x"), call("terminal.exec", command="true"), final(summary="x")])
        assert svc.run_next() is None
        record = world.store.get(contract.task_id)
        assert record.attempts == n
    assert record.status is TaskStatus.PAUSED
    assert record.status_reason == "execution_unavailable_repeatedly"
    assert world([final(summary="x")]).run_next() is None  # not claimed again


def test_a_replaced_daemon_defers_rather_than_fails(world, daemon):
    world.provider.verify_daemon()  # bound to ENGINE-A
    daemon.daemon_id = "ENGINE-B"
    contract = _submit(world)
    assert world([plan(), final(summary="x")]).run_next() is None
    record = world.store.get(contract.task_id)
    assert record.status is TaskStatus.QUEUED and record.attempts == 0


def test_an_interrupted_check_defers_instead_of_failing_validation(tmp_path, daemon):
    provider = ContainerEnvironmentProvider(
        daemon, WorkspaceManager(tmp_path / "ws"), image="w:t", daemon="rootless"
    )
    env = provider.provision(EnvironmentRequest(task_id="t-check", attempt_id="a" * 32))
    code = tmp_path / "check"
    code.mkdir()
    run = CheckRun(
        check_id="c", version=1, code_dir=str(code), command=("true",), stdin="{}", cycle=1
    )
    daemon.exec_fault = "interrupted"
    with pytest.raises(EnvironmentUnavailable, match="check c"):
        env.run_check(run)
    daemon.up = False
    with pytest.raises(EnvironmentUnavailable):
        env.run_check(run)
    env.close()


def test_deferral_is_fenced_by_the_lease(world):
    contract = _submit(world)
    lease = world.store.claim("w", 60, Capacity(4, 0))
    world.store.defer(lease, "execution_unavailable")
    assert world.store.get(contract.task_id).status is TaskStatus.QUEUED
    with pytest.raises(LeaseLost):
        world.store.defer(lease, "execution_unavailable")


def test_metrics_report_the_execution_state_and_deferrals(world, daemon):
    health = ExecutionHealth(world.provider)
    daemon.up = False
    text = render(world.store.stats(), execution=health.probe(), deferred=2)
    assert 'crowsnest_runtime_execution_state{state="unavailable"} 1' in text
    assert 'crowsnest_runtime_execution_state{state="ready"} 0' in text
    assert "crowsnest_runtime_attempts_deferred_total 2" in text


# --- the Docker backend classifies by its own checks, never by command output -----------


class _Cli:
    """Answers the docker CLI: ``inspect`` from a queue, ``exec`` with a fixed result."""

    def __init__(self, inspect: list, exec_result=(1, "", "")) -> None:
        self.inspect = list(inspect)
        self.exec_result = exec_result
        self.calls: list[str] = []

    def __call__(self, argv, **_):
        self.calls.append(argv[1])
        if argv[1] == "inspect":
            code, out, err = self.inspect.pop(0)
            return subprocess.CompletedProcess(argv, code, stdout=out, stderr=err)
        if argv[1] == "exec":
            code, out, err = self.exec_result
            return subprocess.CompletedProcess(argv, code, stdout=out, stderr=err)
        raise AssertionError(argv)


RUNNING = (0, "true 2026-12-15T00:00:00Z\n", "")
GONE = (1, "", "Error: No such container: cn-x")
STOPPED = (0, "false 2026-12-15T00:00:00Z\n", "")
RESTARTED = (0, "true 2026-12-15T00:05:00Z\n", "")
DOWN = (1, "", "Cannot connect to the Docker daemon at unix:///run/x.sock. Is it running?")
HANDLE = WorkerHandle(worker_id="cid", name="cn-x")


def _exec(cli):
    return DockerBackend(runner=cli).exec(HANDLE, ["sh", "-c", "x"], timeout_s=5, max_output=100)


@pytest.mark.parametrize(
    "before, error",
    [(GONE, WorkerLost), (STOPPED, WorkerLost), (DOWN, DaemonUnavailable)],
)
def test_a_command_is_not_sent_to_a_worker_that_is_not_running(before, error):
    cli = _Cli([before])
    with pytest.raises(error):
        _exec(cli)
    assert "exec" not in cli.calls


@pytest.mark.parametrize("after", [GONE, STOPPED, RESTARTED, DOWN])
def test_a_failure_with_the_worker_gone_is_an_unknown_outcome(after):
    with pytest.raises(WorkerInterrupted):
        _exec(_Cli([RUNNING, after], exec_result=(137, "", "")))


def test_command_output_cannot_fake_an_infrastructure_failure():
    # The agent prints what the docker CLI prints when the daemon is down; the
    # worker is still running, so this is an ordinary failed command.
    fake = "Cannot connect to the Docker daemon at unix:///x. Is the docker daemon running?"
    res = _exec(_Cli([RUNNING, RUNNING], exec_result=(1, "", fake)))
    assert res.exit_code == 1 and fake in res.stderr


def test_a_successful_command_needs_no_second_check():
    cli = _Cli([RUNNING], exec_result=(0, "ok", ""))
    assert _exec(cli).stdout == "ok"
    assert cli.calls == ["inspect", "exec"]


def test_management_commands_classify_an_unreachable_daemon():
    backend = DockerBackend(runner=lambda argv, **_: subprocess.CompletedProcess(argv, *DOWN))
    with pytest.raises(DaemonUnavailable):
        backend.reap("t-1")
    with pytest.raises(DaemonUnavailable):
        backend.daemon_identity()


def test_mismatch_and_unavailability_are_both_environment_unavailable():
    assert issubclass(DaemonMismatch, EnvironmentUnavailable)
    assert issubclass(DaemonUnavailable, EnvironmentUnavailable)
    assert issubclass(WorkerLost, EnvironmentUnavailable)
    assert not issubclass(WorkerInterrupted, EnvironmentUnavailable)


# --- end to end: `serve` with a fake docker CLI -------------------------------------------

FAKE_DOCKER = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, os, sys
    state = json.load(open(os.environ["FAKE_DOCKER_STATE"]))
    if sys.argv[1] == "info":
        if not state["up"]:
            sys.stderr.write("Cannot connect to the Docker daemon at unix:///fake.sock. "
                             "Is the docker daemon running?\\n")
            sys.exit(1)
        opts = ["name=seccomp,profile=builtin"] + (["name=rootless"] if state["rootless"] else [])
        print(json.dumps({"id": state["id"], "security_options": opts}))
        sys.exit(0)
    sys.stderr.write("unexpected docker call\\n")
    sys.exit(2)
    """
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(url: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _post(url: str, body: dict) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read())


def _wait(pred, timeout: float = 15.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        time.sleep(0.05)
    raise AssertionError("condition not reached in time")


def test_serve_readiness_and_admission_follow_the_daemon(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    state = tmp_path / "docker-state.json"

    def set_state(**kw):
        cur = json.loads(state.read_text()) if state.exists() else {}
        cur.update(kw)
        state.write_text(json.dumps(cur))

    set_state(up=True, id="ENGINE-A", rootless=True)
    port = _free_port()
    (tmp_path / "agents").mkdir()
    (tmp_path / "runtime.yaml").write_text(
        textwrap.dedent(
            f"""\
            schema_version: 1
            policy: {{max_side_effect: read}}
            agents_dir: agents
            registry: {{source: files}}
            execution:
              backend: docker
              daemon: rootless
              image: w:t
              workspace_root: {tmp_path}/ws
              readiness: {{probe_seconds: 0.2, max_age_seconds: 5}}
            results_dir: {tmp_path}/results
            service:
              store: {{backend: sqlite, path: {tmp_path}/state/rt.db}}
              max_concurrent: 1
              reserved_for_directors: 0
            integration:
              intake:
                host: 127.0.0.1
                port: {port}
                directors: {{interface-agent-penny: penny}}
                accept_tasks: true
            """
        )
    )
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith(("CROWSNEST_", "DOCKER_"))},
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_DOCKER_STATE": str(state),
        # The package may not be installed (certification runs from the checkout).
        "PYTHONPATH": str(ROOT / "src"),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "crowsnest_runtime", "serve", "-c", str(tmp_path / "runtime.yaml")],
        env=env,
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"

    def ready_state():
        try:
            code, body = _get(f"{base}/ready")
        except OSError:
            return None
        return code, body.get("execution", {}).get("state")

    def submit():
        contract = json.loads(make_contract().model_dump_json())
        return _post(
            f"{base}/v1/deliveries",
            {
                "event_id": str(uuid.uuid4()),
                "event_type": TASK_REQUESTED,
                "source_service": "interface-agent-penny",
                "payload": {"contract": contract},
            },
        )

    try:
        _wait(lambda: ready_state() == (200, "ready"))
        assert _get(f"{base}/health")[0] == 200
        set_state(up=False)  # crash / restart / missing socket
        _wait(lambda: ready_state() == (503, "unavailable"))
        assert _get(f"{base}/health")[0] == 200  # alive, just not ready
        out = submit()
        assert out["outcome"] == "rejected" and out["detail"].startswith("execution_unavailable")
        metrics = urllib.request.urlopen(f"{base}/metrics", timeout=3).read().decode()
        assert 'crowsnest_runtime_execution_state{state="unavailable"} 1' in metrics
        set_state(up=True)  # the same daemon is back: recovers with no action
        _wait(lambda: ready_state() == (200, "ready"))
        assert submit()["outcome"] == "accepted"
        set_state(id="ENGINE-B")  # replaced daemon / redirected socket
        _wait(lambda: ready_state() == (503, "mismatch"))
        set_state(up=False)
        _wait(lambda: ready_state() == (503, "unavailable"))
        set_state(up=True)
        _wait(lambda: ready_state() == (503, "mismatch"))  # still needs an operator
    finally:
        proc.terminate()
        try:
            proc.wait(20)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_status_exits_nonzero_when_the_worker_daemon_is_unreachable(tmp_path):
    (tmp_path / "agents").mkdir()
    (tmp_path / "runtime.yaml").write_text(
        textwrap.dedent(
            f"""\
            schema_version: 1
            agents_dir: agents
            execution: {{backend: docker, daemon: rootless, workspace_root: {tmp_path}/ws}}
            service: {{store: {{backend: sqlite, path: {tmp_path}/rt.db}}}}
            """
        )
    )
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("CROWSNEST_")},
        "DOCKER_HOST": f"unix://{tmp_path}/no-daemon.sock",
        "PYTHONPATH": str(ROOT / "src"),
    }
    proc = subprocess.run(
        [sys.executable, "-m", "crowsnest_runtime", "status", "--json", "-c", "runtime.yaml"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1, proc.stderr
    assert json.loads(proc.stdout)["execution"]["state"] == "unavailable"


# --- no duplicate external effects across deferral and resumption --------------------------


def test_a_completed_command_is_not_repeated_when_a_deferred_task_resumes(world, daemon):
    """The runtime never re-executes a settled action on resumption: work done
    before the deferral is restored from the checkpoint and ledger, and the
    resumed model is shown it (so it has no reason to ask again)."""
    contract = _submit(world)
    first = "echo pay >> /out/ledger"
    second = "echo report >> /out/ledger"
    svc = world(
        [
            plan("pay", "report"),
            call("terminal.exec", command=first),
            call("terminal.exec", command=second),
        ]
    )
    original_exec = daemon.exec
    failed = []

    def exec_failing_on_second(handle, argv, **kw):
        if second in " ".join(argv) and not failed:
            failed.append(True)
            raise WorkerLost("worker gone before the command was sent")
        return original_exec(handle, argv, **kw)

    daemon.exec = exec_failing_on_second
    assert svc.run_next() is None  # deferred at the second command
    assert world.store.get(contract.task_id).status is TaskStatus.QUEUED

    # A fresh model that reads its transcript, as a real one does.
    seen = []

    def next_step(request):
        text = str(request.messages)
        seen.append(text)
        return call("terminal.exec", command=second if first in text else first)

    resumed = world([next_step, final(summary="done")])
    done = resumed.run_next()
    assert done is not None and done.status is TaskStatus.COMPLETED, done
    runs = [" ".join(c) for c in daemon.commands]
    assert sum(first in r for r in runs) == 1, runs  # never repeated by the runtime
    assert sum(second in r for r in runs) == 1, runs  # run once, after "not executed"
    assert first in seen[0] and "not executed" in seen[0]
