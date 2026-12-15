"""Real-container isolation checks. Run with ``make test-docker``.

Skipped unless CROWSNEST_DOCKER_TESTS=1 and the worker image exists.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import uuid

import pytest

from crowsnest_runtime.core.ports import EnvironmentRequest
from crowsnest_runtime.execution import (
    TERMINAL_TOOL,
    ContainerEnvironmentProvider,
    DockerBackend,
    WorkspaceManager,
)

IMAGE = os.environ.get("CROWSNEST_WORKER_IMAGE", "crowsnest-runtime-worker:latest")


def _image_present() -> bool:
    if not shutil.which("docker"):
        return False
    r = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, check=False)
    return r.returncode == 0


ENABLED = os.environ.get("CROWSNEST_DOCKER_TESTS") == "1" and _image_present()
pytestmark = pytest.mark.skipif(
    not ENABLED,
    reason="set CROWSNEST_DOCKER_TESTS=1 and build the worker image (make worker-image)",
)
# The suite runs against whichever daemon DOCKER_HOST names, rootful or rootless
# (ADR-47); the runtime is told which, as an operator would tell it.
DAEMON = ("rootless" if DockerBackend().is_rootless() else "rootful") if ENABLED else "rootful"


@pytest.fixture
def env(tmp_path):
    wm = WorkspaceManager(tmp_path / "ws")
    (wm.root / "shared" / "ref").mkdir()
    (wm.root / "shared" / "ref" / "input.txt").write_text("reference")
    provider = ContainerEnvironmentProvider(
        DockerBackend(), wm, image=IMAGE, daemon=DAEMON, command_timeout_s=20
    )
    e = provider.provision(
        EnvironmentRequest(
            task_id=f"t-{uuid.uuid4().hex[:8]}",
            attempt_id=uuid.uuid4().hex,
            shared_workspaces=(("ref", "read"),),
        )
    )
    yield e
    e.close()


def sh(env, command: str):
    tool = env.tools[0]
    r = tool.invoke(TERMINAL_TOOL, {"command": command}, uuid.uuid4().hex)
    return r.output


def test_runs_as_non_root_without_capabilities(env):
    out = sh(env, "id -u; grep CapEff /proc/self/status")
    uid, cap = out["stdout"].split("\n")[:2]
    # Rootless: container root is the runtime's unprivileged host user (ADR-47; see
    # test_worker_files_belong_to_the_runtime_user_on_either_daemon). Never host root.
    assert uid == "0" if DAEMON == "rootless" else uid != "0"
    assert cap.split()[-1] == "0000000000000000"


def test_root_filesystem_is_read_only(env):
    assert sh(env, "touch /usr/x")["exit_code"] != 0
    assert sh(env, "touch /workspace/x && touch /out/y")["exit_code"] == 0


def test_no_network(env):
    out = sh(env, "python3 -c \"import socket; socket.create_connection(('1.1.1.1', 53), 3)\"")
    assert out["exit_code"] != 0
    assert sh(env, "ls /sys/class/net")["stdout"].split() == ["lo"]


def test_no_container_runtime_socket(env):
    out = sh(env, "ls -la /var/run/docker.sock /run/docker.sock 2>&1; echo done")
    assert "No such file" in out["stdout"]


def test_shared_read_grant_is_read_only(env):
    assert sh(env, "cat /shared/ref/input.txt")["stdout"] == "reference"
    assert sh(env, "echo x > /shared/ref/input.txt")["exit_code"] != 0


def test_pid_limit_contains_fork_bomb(env):
    out = sh(env, "for i in $(seq 1 600); do sleep 5 & done 2>&1 | tail -1; echo end")
    assert "end" in out["stdout"]
    assert "Resource temporarily unavailable" in out["stdout"] or "fork" in out["stdout"].lower()


@pytest.fixture
def limited(tmp_path):
    from crowsnest_runtime.execution.spec import ResourceLimits

    provider = ContainerEnvironmentProvider(
        DockerBackend(),
        WorkspaceManager(tmp_path / "ws"),
        image=IMAGE,
        daemon=DAEMON,
        command_timeout_s=30,
        limits=ResourceLimits(cpus=0.5, memory_mb=128, pids=64),
    )
    e = provider.provision(
        EnvironmentRequest(task_id=f"t-{uuid.uuid4().hex[:8]}", attempt_id=uuid.uuid4().hex)
    )
    yield e
    e.close()


def test_cpu_memory_and_pid_limits_are_applied_by_the_kernel(limited):
    # cgroup v2 files inside the worker: the limits reach the kernel on either
    # daemon (rootless needs cpu/memory/pids delegated to the runtime user).
    out = sh(
        limited, "cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/memory.max /sys/fs/cgroup/pids.max"
    )
    cpu, memory, pids = out["stdout"].split("\n")[:3]
    assert cpu.split() == ["50000", "100000"]
    assert int(memory) == 128 * 1024 * 1024
    assert int(pids) == 64


def test_cpu_limit_throttles_a_busy_loop(limited):
    script = (
        "import time\n"
        "end = time.time() + 2\n"
        "while time.time() < end: pass\n"
        "print(open('/sys/fs/cgroup/cpu.stat').read())\n"
    )
    out = sh(limited, f'python3 -c "{script}"')
    stat = dict(line.split() for line in out["stdout"].strip().splitlines())
    assert int(stat["nr_throttled"]) > 0
    # 2 s of wall time at half a CPU: well under 2 s of CPU time
    assert int(stat["usage_usec"]) < 1_600_000


def test_memory_limit_kills_a_runaway_allocation(limited):
    out = sh(
        limited, "python3 -c \"b = bytearray(512 * 1024 * 1024); print('allocated')\"; echo rc=$?"
    )
    assert "allocated" not in out["stdout"]
    assert "rc=137" in out["stdout"] or "MemoryError" in out["stderr"] + out["stdout"]
    events = sh(limited, "cat /sys/fs/cgroup/memory.events")["stdout"]
    counts = dict(line.split() for line in events.strip().splitlines())
    assert int(counts["oom_kill"]) >= 1 or "MemoryError" in out["stderr"] + out["stdout"]


def test_no_host_paths_devices_or_privileges(env):
    out = sh(
        env,
        "ls /home /root /etc/docker 2>&1 | head -3; echo ---;"
        " ls /dev; echo ---; cat /proc/self/status | grep -E 'NoNewPrivs|Seccomp:'",
    )
    head, devices, status = out["stdout"].split("---")
    assert "agent" not in head and "lukas" not in head
    assert set(devices.split()) <= {
        "console",
        "core",
        "fd",
        "full",
        "mqueue",
        "null",
        "ptmx",
        "pts",
        "random",
        "shm",
        "stderr",
        "stdin",
        "stdout",
        "tty",
        "urandom",
        "zero",
    }
    assert "NoNewPrivs:\t1" in status
    assert "Seccomp:\t2" in status
    # mounting needs CAP_SYS_ADMIN, which every worker lacks
    assert sh(env, "mount -t tmpfs none /mnt")["exit_code"] != 0


def test_timeout_kills_command(tmp_path):
    wm = WorkspaceManager(tmp_path)
    provider = ContainerEnvironmentProvider(
        DockerBackend(), wm, image=IMAGE, daemon=DAEMON, command_timeout_s=2
    )
    e = provider.provision(EnvironmentRequest(task_id="t-timeout", attempt_id=uuid.uuid4().hex))
    try:
        out = sh(e, "sleep 30")
        assert out["timed_out"] is True
    finally:
        e.close()


def test_worker_removed_and_outputs_kept(tmp_path):
    wm = WorkspaceManager(tmp_path)
    provider = ContainerEnvironmentProvider(DockerBackend(), wm, image=IMAGE, daemon=DAEMON)
    attempt = uuid.uuid4().hex
    e = provider.provision(EnvironmentRequest(task_id="t-keep", attempt_id=attempt))
    sh(e, "echo result > /out/report.txt; echo junk > /workspace/tmp.txt")
    name = e.describe()["worker"]
    e.close()
    assert e.retained_outputs == ["report.txt"]
    r = subprocess.run(["docker", "inspect", name], capture_output=True, check=False)
    assert r.returncode != 0
    assert (e.workspace.out / "report.txt").read_text() == "result\n"
    assert not e.workspace.work.exists()


def test_python_via_stdin(env):
    tool = env.tools[0]
    code = (
        "import csv, sys\n"
        "rows = list(csv.reader(open('/shared/ref/input.txt')))\n"
        "print(len(rows), 'it\\'s \"ok\"')\n"
    )
    out = tool.invoke("terminal.python", {"code": code}, uuid.uuid4().hex).output
    assert out["exit_code"] == 0, out
    assert out["stdout"].strip() == '1 it\'s "ok"'


def test_stale_worker_of_same_task_is_reaped(tmp_path):
    wm = WorkspaceManager(tmp_path / "ws")
    provider = ContainerEnvironmentProvider(DockerBackend(), wm, image=IMAGE, daemon=DAEMON)
    task_id = f"t-{uuid.uuid4().hex[:8]}"

    def workers() -> list[str]:
        return subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"label=io.crowsnest.runtime.task_id={task_id}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()

    provider.provision(EnvironmentRequest(task_id=task_id, attempt_id=uuid.uuid4().hex))
    assert len(workers()) == 1  # left running, as if its process had died
    fresh = provider.provision(EnvironmentRequest(task_id=task_id, attempt_id=uuid.uuid4().hex))
    assert len(workers()) == 1
    fresh.close()
    assert workers() == []


# --- registered checks run isolated (ADR-43) ------------------------------------------

PROBE = r"""
import json, os, socket, sys
req = json.load(sys.stdin)
seen = {}
try:
    socket.create_connection(("1.1.1.1", 53), timeout=2)
    seen["network"] = "reachable"
except OSError:
    seen["network"] = "none"
for path in ("/evidence/probe.txt", "/check/x", "/shared/ref/x"):
    try:
        open(path, "w").write("x")
        seen[path] = "writable"
    except OSError:
        seen[path] = "read-only"
seen["out"] = os.listdir("/out") if os.path.isdir("/out") else None
seen["workspace_files"] = os.listdir("/workspace") if os.path.isdir("/workspace") else None
seen["shared"] = open("/shared/ref/input.txt").read()
seen["evidence"] = open(req["deliverables"]["report"]["file"]).read()
seen["uid"] = os.getuid()
print(json.dumps({"passed": True, "findings": [json.dumps(seen)]}))
"""


def test_checks_run_isolated_and_see_only_evidence(env, tmp_path):
    from crowsnest_runtime.core.ports import CheckRun

    sh(env, "printf 'agent report' > /out/report.md && echo secret > /workspace/scratch.txt")
    captured = env.capture("report", "/out/report.md", max_bytes=1000, cycle=0)
    assert captured.content == b"agent report"
    code = tmp_path / "probe"
    code.mkdir()
    (code / "check.py").write_text(PROBE)
    payload = {"deliverables": {"report": {"file": captured.check_path}}}
    import json

    res = env.run_check(
        CheckRun(
            check_id="probe",
            version=1,
            code_dir=str(code),
            command=("python3", "/check/check.py"),
            stdin=json.dumps(payload),
            cycle=0,
            timeout_s=30,
        )
    )
    assert res.exit_code == 0, res.stderr
    seen = json.loads(json.loads(res.stdout)["findings"][0])
    assert seen["network"] == "none"
    assert set(seen[p] for p in ("/evidence/probe.txt", "/check/x", "/shared/ref/x")) == {
        "read-only"
    }
    assert seen["out"] in (None, [])  # the agent's live outputs are not visible
    assert seen["workspace_files"] in (None, [])  # nor its scratch space
    assert seen["shared"] == "reference" and seen["evidence"] == "agent report"
    assert seen["uid"] == 0 if DAEMON == "rootless" else seen["uid"] != 0
    # The check worker is gone afterwards; only the agent's worker remains.
    out = subprocess.run(
        ["docker", "ps", "-a", "--filter", "label=io.crowsnest.runtime.role=check", "-q"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == ""


def test_reference_reconciliation_check_in_a_real_worker(tmp_path):
    from pathlib import Path

    from crowsnest_runtime.core.ports import InputRequest
    from crowsnest_runtime.validation.checks import (
        CheckSpec,
        InputRule,
        ParamRule,
        directory_digest,
        run_check,
    )

    root = Path(__file__).resolve().parents[1] / "examples" / "live-reconciliation"
    wm = WorkspaceManager(tmp_path / "ws")
    shared = wm.root / "shared" / "recon"
    shared.mkdir()
    for name in ("invoices.csv", "payments.csv"):
        shutil.copy(root / "data" / name, shared / name)
    code = tmp_path / "check"
    shutil.copytree(root / "checks" / "reconciliation", code)
    provider = ContainerEnvironmentProvider(DockerBackend(), wm, image=IMAGE, daemon=DAEMON)
    task_id = str(uuid.uuid4())
    e = provider.provision(
        EnvironmentRequest(
            task_id=task_id,
            attempt_id=uuid.uuid4().hex,
            shared_workspaces=(("recon", "read"),),
            inputs=(
                InputRequest(workspace="recon", path="invoices.csv"),
                InputRequest(workspace="recon", path="payments.csv"),
            ),
        )
    )
    try:
        spec = CheckSpec(
            id="reconciliation.reference",
            version=1,
            digest=directory_digest(code),
            code_dir=code,
            command=("python3", "/check/check.py"),
            params={
                "invoices": ParamRule(required=True, input=InputRule()),
                "payments": ParamRule(required=True, input=InputRule()),
                "summary": ParamRule(),
                "scope": ParamRule(),
            },
        )
        invented = {
            "total_invoiced": 19348.09,
            "total_received": 17273.35,
            "net_difference": -2074.74,
            "discrepancies": [
                {
                    "invoice_id": f"INV10{i}",
                    "type": "underpaid",
                    "invoiced_amount": 100,
                    "received_amount": 150,
                    "difference": 50,
                }
                for i in range(1, 7)
            ],
        }
        verdict = run_check(
            e,
            spec,
            task_id="t",
            params={
                "invoices": "recon/invoices.csv",
                "payments": "recon/payments.csv",
                "summary": "reconciliation_summary",
                "scope": "summary_only",
            },
            deliverables={"reconciliation_summary": {"kind": "value", "value": invented}},
            shared=["recon"],
            cycle=0,
            inputs=e.input_evidence,
        )
        assert not verdict.passed
        assert any("sum to 300" in f for f in verdict.findings)
        assert any("not a verified structured file" in f for f in verdict.findings)
    finally:
        e.close()


@pytest.mark.parametrize("report_ok", [True, False])
def test_mandatory_report_coverage_end_to_end_in_real_workers(tmp_path, report_ok):
    # ADR-45: with the report parameter omitted, the shipped check still examines the
    # report's evidence copy inside a real worker, verifies its hash and says so.
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).parent))
    from conftest import MODEL, FixedClock, activate, make_definition
    from test_result_integrity import (
        AGENT,
        EXAMPLE,
        PARAMS,
        REPORT,
        _contract,
        _final,
        _policy,
        _registry_with,
        _writes,
    )

    from crowsnest_runtime import AgentRuntime, InMemoryRegistry, TaskStatus
    from crowsnest_runtime.adapters.models import FixedModelRouter, ScriptedModel
    from crowsnest_runtime.adapters.sinks import InMemoryEventSink

    wm = WorkspaceManager(tmp_path / "ws")
    shared = wm.root / "shared" / "recon"
    shared.mkdir()
    for name in ("invoices.csv", "payments.csv"):
        shutil.copy(EXAMPLE / "data" / name, shared / name)
    report = REPORT if report_ok else REPORT.replace("-2,074.74", "2,074.74")
    reg = InMemoryRegistry()
    activate(reg, make_definition(name=AGENT))
    contract = _contract(
        validation_policy={
            "max_correction_cycles": 0,
            "checks": [
                {
                    "id": "reconciliation.reference",
                    "params": {k: PARAMS[k] for k in ("invoices", "payments")},
                }
            ],
        }
    )
    rt = AgentRuntime(
        registry=reg,
        models=FixedModelRouter({MODEL: ScriptedModel([*_writes(report=report), _final()])}),
        environment=ContainerEnvironmentProvider(DockerBackend(), wm, image=IMAGE, daemon=DAEMON),
        events=InMemoryEventSink(),
        clock=FixedClock(),
        global_policy=_policy(),
        checks=_registry_with(),
    )
    result = rt.run(contract)
    [record] = result.validation_evidence
    [outcome] = record.checks
    covered = {c.deliverable: c.sha256 for c in outcome.covered}
    assert covered == {a.name: a.sha256 for a in record.artifacts}
    if report_ok:
        assert result.status is TaskStatus.COMPLETED, result.outstanding_issues
    else:
        assert result.status is TaskStatus.FAILED
        assert any("net_difference as 2,074.74" in i for i in result.outstanding_issues)


def test_agent_and_checks_work_on_the_same_immutable_input_snapshot(tmp_path):
    # ADR-46 in real containers: the agent sees the snapshot, not the live source, and
    # cannot change it (overwrite, append, delete, rename); an external change to the
    # live source after capture reaches neither the agent nor the check, which sees
    # /inputs and not /shared.
    from pathlib import Path

    from crowsnest_runtime.core.ports import CheckRun, InputRequest

    root = Path(__file__).resolve().parents[1] / "examples" / "live-reconciliation"
    wm = WorkspaceManager(tmp_path / "ws")
    shared = wm.root / "shared" / "recon"
    shared.mkdir()
    shutil.copy(root / "data" / "payments.csv", shared / "payments.csv")
    original = (shared / "payments.csv").read_bytes()
    provider = ContainerEnvironmentProvider(
        DockerBackend(), wm, image=IMAGE, daemon=DAEMON, command_timeout_s=20
    )
    task_id = str(uuid.uuid4())
    e = provider.provision(
        EnvironmentRequest(
            task_id=task_id,
            attempt_id=uuid.uuid4().hex,
            shared_workspaces=(("recon", "read"),),
            inputs=(InputRequest(workspace="recon", path="payments.csv"),),
        )
    )
    try:
        [record] = e.input_evidence.files
        snapshot = wm.inputs_dir(task_id) / "files" / record.file
        # An external process changes the live source after capture.
        (shared / "payments.csv").write_bytes(original + b"PAY-8,INV-9999,2026-10-31,1.00\n")
        changed = (shared / "payments.csv").read_bytes()
        attacks = [
            "echo 'PAY-9,INV-9999,2026-10-31,100.00' >> /shared/recon/payments.csv",
            "echo 'x' > /shared/recon/payments.csv",
            "rm -f /shared/recon/payments.csv",
            "mv /shared/recon/payments.csv /shared/recon/old.csv",
            "echo 'x' >> /inputs/recon/payments.csv",
            "rm -f /inputs/recon/payments.csv",
        ]
        for attack in attacks:
            assert sh(e, attack)["exit_code"] != 0, attack
        seen = sh(e, "sha256sum /shared/recon/payments.csv /inputs/recon/payments.csv")
        assert seen["stdout"].count(record.sha256) == 2  # the snapshot, not the live file
        assert (shared / "payments.csv").read_bytes() == changed
        assert snapshot.read_bytes() == original
        assert hashlib.sha256(original).hexdigest() == record.sha256
        code = tmp_path / "probe"
        code.mkdir()
        (code / "probe.sh").write_text("ls /inputs/recon; ls /shared/recon 2>&1 || true\n")
        res = e.run_check(
            CheckRun(
                check_id="probe",
                version=1,
                code_dir=str(code),
                command=("sh", "/check/probe.sh"),
                stdin="{}",
                cycle=0,
                snapshot_inputs=True,
            )
        )
        assert res.stdout.split()[0] == "payments.csv"
        assert "No such file" in res.stdout  # no /shared view for a check with inputs
    finally:
        e.close()


def test_worker_files_belong_to_the_runtime_user_on_either_daemon(tmp_path):
    # On a rootful daemon workers run as the runtime's own uid; on a rootless one as
    # container root, which the daemon maps to that same unprivileged host user.
    # Either way what a worker writes is the runtime's, and never host root's.
    wm = WorkspaceManager(tmp_path / "ws")
    provider = ContainerEnvironmentProvider(DockerBackend(), wm, image=IMAGE, daemon=DAEMON)
    e = provider.provision(
        EnvironmentRequest(task_id=f"t-{uuid.uuid4().hex[:8]}", attempt_id=uuid.uuid4().hex)
    )
    try:
        assert sh(e, "echo x > /out/owned.txt")["exit_code"] == 0
        written = e.workspace.out / "owned.txt"
        assert written.stat().st_uid == os.getuid() != 0
    finally:
        e.close()


def test_a_wrongly_declared_daemon_runs_nothing(tmp_path):
    from crowsnest_runtime.execution.spec import BackendError

    wrong = "rootful" if DAEMON == "rootless" else "rootless"
    provider = ContainerEnvironmentProvider(
        DockerBackend(), WorkspaceManager(tmp_path / "ws"), image=IMAGE, daemon=wrong
    )
    with pytest.raises(BackendError, match="rootless"):
        provider.provision(
            EnvironmentRequest(task_id=f"t-{uuid.uuid4().hex[:8]}", attempt_id=uuid.uuid4().hex)
        )


# A second, different daemon (e.g. the rootful one while DOCKER_HOST names the
# rootless one). Set CROWSNEST_DOCKER_ALT_HOST to its socket to run these.
ALT_HOST = os.environ.get("CROWSNEST_DOCKER_ALT_HOST")


class _Redirectable:
    """Runs the docker CLI against whichever socket ``host`` currently names."""

    def __init__(self) -> None:
        self.host = os.environ.get("DOCKER_HOST")

    def __call__(self, argv, **kwargs):
        env = dict(os.environ)
        if self.host:
            env["DOCKER_HOST"] = self.host
        else:
            env.pop("DOCKER_HOST", None)
        return subprocess.run(argv, env=env, **kwargs)


def _request():
    return EnvironmentRequest(task_id=f"t-{uuid.uuid4().hex[:8]}", attempt_id=uuid.uuid4().hex)


@pytest.mark.skipif(not ALT_HOST, reason="set CROWSNEST_DOCKER_ALT_HOST to a second daemon")
def test_a_socket_redirected_to_another_daemon_starts_no_worker(tmp_path):
    from crowsnest_runtime.execution.spec import BackendError

    runner = _Redirectable()
    backend = DockerBackend(runner=runner)
    provider = ContainerEnvironmentProvider(
        backend, WorkspaceManager(tmp_path / "ws"), image=IMAGE, daemon=DAEMON
    )
    provider.provision(_request()).close()  # binds to the verified daemon
    runner.host = ALT_HOST
    names_before = subprocess.run(
        ["docker", "ps", "-aq"],
        capture_output=True,
        text=True,
        env={**os.environ, "DOCKER_HOST": ALT_HOST},
    ).stdout
    with pytest.raises(
        BackendError, match="refusing|changed since it was verified|daemon is rootless"
    ):
        provider.provision(_request())
    names_after = subprocess.run(
        ["docker", "ps", "-aq"],
        capture_output=True,
        text=True,
        env={**os.environ, "DOCKER_HOST": ALT_HOST},
    ).stdout
    assert names_after == names_before  # nothing was created on the other daemon
    # Pointing back at the original daemon resumes work: the binding is to it.
    runner.host = os.environ.get("DOCKER_HOST")
    provider.provision(_request()).close()


def test_an_unavailable_daemon_starts_no_worker_after_a_good_check(tmp_path):
    from crowsnest_runtime.execution.spec import BackendError

    runner = _Redirectable()
    provider = ContainerEnvironmentProvider(
        DockerBackend(runner=runner), WorkspaceManager(tmp_path / "ws"), image=IMAGE, daemon=DAEMON
    )
    provider.provision(_request()).close()
    runner.host = f"unix://{tmp_path}/no-daemon.sock"
    with pytest.raises(BackendError, match="cannot reach the worker Docker daemon"):
        provider.provision(_request())
    runner.host = os.environ.get("DOCKER_HOST")  # the same daemon back: work resumes
    provider.provision(_request()).close()


# --- worker lifecycle (ADR-48) ------------------------------------------------------------


def test_a_worker_killed_mid_command_is_an_unknown_outcome_not_a_failure(env):
    import threading

    from crowsnest_runtime.execution.spec import WorkerInterrupted

    worker = env._handle.name
    killer = threading.Timer(
        1.5, lambda: subprocess.run(["docker", "kill", worker], capture_output=True, check=False)
    )
    killer.start()
    try:
        with pytest.raises(WorkerInterrupted):
            sh(env, "sleep 15")
    finally:
        killer.cancel()


def test_no_command_is_sent_to_a_worker_that_is_gone(env):
    from crowsnest_runtime.core.ports import EnvironmentUnavailable
    from crowsnest_runtime.execution.spec import WorkerLost

    subprocess.run(["docker", "rm", "-f", env._handle.name], capture_output=True, check=True)
    with pytest.raises(WorkerLost) as caught:
        sh(env, "echo should-not-run")
    assert isinstance(caught.value, EnvironmentUnavailable)


def test_a_command_imitating_an_unreachable_daemon_is_an_ordinary_failure(env):
    command = (
        "echo 'Cannot connect to the Docker daemon at unix:///run/x.sock. "
        "Is the docker daemon running?' >&2; exit 1"
    )
    r = env.tools[0].invoke(TERMINAL_TOOL, {"command": command}, uuid.uuid4().hex)
    assert not r.ok and r.error == "exit code 1"
    assert "Cannot connect to the Docker daemon" in str(r.output)
