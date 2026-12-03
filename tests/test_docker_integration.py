"""Real-container isolation checks. Run with ``make test-docker``.

Skipped unless CROWSNEST_DOCKER_TESTS=1 and the worker image exists.
"""

from __future__ import annotations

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


pytestmark = pytest.mark.skipif(
    os.environ.get("CROWSNEST_DOCKER_TESTS") != "1" or not _image_present(),
    reason="set CROWSNEST_DOCKER_TESTS=1 and build the worker image (make worker-image)",
)


@pytest.fixture
def env(tmp_path):
    wm = WorkspaceManager(tmp_path / "ws")
    (wm.root / "shared" / "ref").mkdir()
    (wm.root / "shared" / "ref" / "input.txt").write_text("reference")
    provider = ContainerEnvironmentProvider(DockerBackend(), wm, image=IMAGE, command_timeout_s=20)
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
    assert uid != "0"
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


def test_timeout_kills_command(tmp_path):
    wm = WorkspaceManager(tmp_path)
    provider = ContainerEnvironmentProvider(DockerBackend(), wm, image=IMAGE, command_timeout_s=2)
    e = provider.provision(EnvironmentRequest(task_id="t-timeout", attempt_id=uuid.uuid4().hex))
    try:
        out = sh(e, "sleep 30")
        assert out["timed_out"] is True
    finally:
        e.close()


def test_worker_removed_and_outputs_kept(tmp_path):
    wm = WorkspaceManager(tmp_path)
    provider = ContainerEnvironmentProvider(DockerBackend(), wm, image=IMAGE)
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
    provider = ContainerEnvironmentProvider(DockerBackend(), wm, image=IMAGE)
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
