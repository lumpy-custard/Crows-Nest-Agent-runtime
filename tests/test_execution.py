"""Phase 2: worker hardening, workspaces, terminal and environment lifecycle."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from conftest import MODEL, FixedClock, call, final, make_contract, make_definition, plan
from pydantic import ValidationError

from crowsnest_runtime import AgentRuntime, CapabilityScope, SideEffectLevel, TaskStatus
from crowsnest_runtime.adapters.models import FixedModelRouter, ScriptedModel
from crowsnest_runtime.core.contracts import ActionOutcome, WorkspaceGrant
from crowsnest_runtime.execution import (
    TERMINAL_TOOL,
    ContainerEnvironmentProvider,
    ExecResult,
    FakeBackend,
    Mount,
    WorkerSpec,
    WorkspaceManager,
    build_run_args,
)
from crowsnest_runtime.execution.docker import DockerBackend
from crowsnest_runtime.execution.spec import BackendError, DaemonIdentity, DaemonUnavailable
from crowsnest_runtime.execution.workspace import WorkspaceError

# --- hardening ---------------------------------------------------------------


def _spec(tmp_path: Path, **kw) -> WorkerSpec:
    fields = {
        "name": "cn-test",
        "image": "crowsnest-runtime-worker:latest",
        "mounts": (Mount(source=tmp_path, target="/workspace", read_only=False),),
        "user": "1000:1000",
    }
    fields.update(kw)
    return WorkerSpec(**fields)


def test_run_args_are_hardened(tmp_path):
    args = build_run_args(_spec(tmp_path))
    for flag in (
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--network=none",
        "--user=1000:1000",
        "--pids-limit=256",
        "--memory=1024m",
        "--memory-swap=1024m",
        "--ipc=none",
    ):
        assert flag in args
    joined = " ".join(args)
    assert "--privileged" not in joined
    assert "docker.sock" not in joined
    assert "--cap-add" not in joined
    assert f"{tmp_path.resolve()}:/workspace:rw,z" in args
    # Image comes after all options, so it cannot be read as one.
    assert args[-2:] == ["crowsnest-runtime-worker:latest", "infinity"]


@pytest.mark.parametrize(
    "source",
    ["/var/run/docker.sock", "/run/docker.sock", "/etc", "/etc/shadow", "/proc/1", "/root"],
)
def test_dangerous_mount_sources_rejected(source):
    with pytest.raises(ValidationError):
        Mount(source=Path(source), target="/x")


@pytest.mark.parametrize(
    "target", ["/", "/etc", "/proc/x", "relative", "/a/../etc", "/a:b", "/a,b"]
)
def test_bad_mount_targets_rejected(tmp_path, target):
    with pytest.raises(ValidationError):
        Mount(source=tmp_path, target=target)


def test_mount_source_symlink_to_socket_rejected(tmp_path):
    link = tmp_path / "innocent"
    link.symlink_to("/var/run/docker.sock")
    with pytest.raises(ValidationError):
        Mount(source=link, target="/x")


def test_relative_or_injected_mount_source_rejected(tmp_path):
    with pytest.raises(ValidationError):
        Mount(source=Path("relative/dir"), target="/x")
    with pytest.raises(ValidationError):
        Mount(source=Path(f"{tmp_path}:/etc"), target="/x")


@pytest.mark.parametrize(
    "overrides",
    [
        {"user": "0:0"},
        {"user": "root"},
        {"image": "--privileged"},
        {"image": "img; rm -rf /"},
        {"env": {"API_TOKEN": "x"}},
        {"env": {"lower": "x"}},
        {"network": "host"},
        {"privileged": True},
    ],
)
def test_worker_spec_refuses_unsafe_settings(tmp_path, overrides):
    with pytest.raises(ValidationError):
        _spec(tmp_path, **overrides)


# --- workspaces --------------------------------------------------------------


def test_workspace_lifecycle_keeps_outputs_only(tmp_path):
    wm = WorkspaceManager(tmp_path)
    ws = wm.create("task-1", "attempt-1")
    (ws.work / "scratch.txt").write_text("tmp")
    (ws.out / "report.md").write_text("result")
    (ws.out / "sub").mkdir()
    (ws.out / "sub" / "data.csv").write_text("a,b")
    (ws.out / "leak").symlink_to("/etc/passwd")
    (ws.out / "leakdir").symlink_to("/etc")

    kept = wm.release(ws)

    assert kept == ["report.md", "sub/data.csv"]
    assert not ws.work.exists()
    assert not (ws.out / "leak").exists() and not (ws.out / "leakdir").is_symlink()


@pytest.mark.parametrize("bad", ["../escape", "a/b", "", ".hidden", "x" * 80])
def test_workspace_ids_cannot_escape(tmp_path, bad):
    wm = WorkspaceManager(tmp_path)
    with pytest.raises(WorkspaceError):
        wm.create(bad, "attempt")
    with pytest.raises(WorkspaceError):
        wm.create("task", "attempt-x", ((bad, "read"),))


def test_shared_workspace_symlink_escape_rejected(tmp_path):
    wm = WorkspaceManager(tmp_path / "root")
    (tmp_path / "outside").mkdir()
    (wm.root / "shared" / "evil").symlink_to(tmp_path / "outside")
    with pytest.raises(WorkspaceError, match="escapes"):
        wm.create("task", "attempt", (("evil", "read"),))


def test_shared_read_grant_needs_existing_workspace(tmp_path):
    wm = WorkspaceManager(tmp_path)
    with pytest.raises(WorkspaceError, match="does not exist"):
        wm.create("task", "a1", (("missing", "read"),))
    ws = wm.create("task", "a2", (("new", "write"),))
    assert ws.shared[0].path.is_dir()


def test_attempts_cannot_reuse_a_workspace(tmp_path):
    wm = WorkspaceManager(tmp_path)
    wm.create("task", "attempt")
    with pytest.raises(WorkspaceError, match="already exists"):
        wm.create("task", "attempt")


# --- runtime integration -----------------------------------------------------


@pytest.fixture
def env_parts(tmp_path):
    backend = FakeBackend(lambda argv: ExecResult(exit_code=0, stdout="hello\n"))
    wm = WorkspaceManager(tmp_path / "ws")
    provider = ContainerEnvironmentProvider(backend, wm, image="worker:test", user="1000:1000")
    return backend, wm, provider


def _runtime(registry, sink, script, provider, tools=()):
    model = ScriptedModel(script)
    rt = AgentRuntime(
        registry=registry,
        models=FixedModelRouter({MODEL: model}),
        tools=list(tools),
        events=sink,
        environment=provider,
        clock=FixedClock(),
    )
    return rt, model


TERMINAL_SCOPE = CapabilityScope(
    allowed_tools=frozenset({TERMINAL_TOOL}), max_side_effect=SideEffectLevel.MODIFY
)


def test_terminal_runs_in_worker_and_worker_is_destroyed(registry, sink, env_parts):
    backend, _, provider = env_parts
    rt, model = _runtime(
        registry,
        sink,
        [plan(), call(TERMINAL_TOOL, command="echo hello"), final(summary="x")],
        provider,
    )
    result = rt.run(make_contract(capability_scope=TERMINAL_SCOPE))

    assert result.status is TaskStatus.COMPLETED
    assert backend.commands == [["sh", "-c", "echo hello"]]
    assert backend.live == set()
    assert len(backend.destroyed) == 1
    types = sink.types()
    assert types.index("environment.ready") < types.index("tools.discovered")
    assert types[-1] == "environment.released"
    ready = sink.events[types.index("environment.ready")].payload
    assert ready["network"] == "none"
    assert TERMINAL_TOOL in [t.name for t in model.requests[0].tools]


def test_terminal_not_granted_never_reaches_worker(registry, sink, env_parts):
    backend, _, provider = env_parts
    rt, _ = _runtime(
        registry, sink, [plan(), call(TERMINAL_TOOL, command="id"), final(summary="x")], provider
    )
    result = rt.run(make_contract())  # default scope: search only, READ ceiling
    assert result.action_ledger[0].outcome is ActionOutcome.DENIED
    assert backend.commands == []
    assert backend.live == set()


@pytest.mark.parametrize(
    "script",
    [
        [plan(), call("search", query="q")],  # pauses on step limit
        [plan()],  # model runs out -> model_error
        [final(summary="no plan")],  # protocol violation
    ],
)
def test_worker_destroyed_on_every_exit_path(registry, sink, env_parts, catalogue, script):
    from crowsnest_runtime import Limits

    backend, _, provider = env_parts
    rt, _ = _runtime(registry, sink, script, provider, tools=[catalogue])
    result = rt.run(make_contract(limits=Limits(max_steps=1)))
    assert result.status in (TaskStatus.PAUSED, TaskStatus.FAILED)
    assert len(backend.started) == 1 and backend.live == set()
    assert sink.types()[-1] == "environment.released"


def test_environment_start_failure_fails_cleanly(registry, sink, tmp_path):
    backend = FakeBackend(fail_start=True)
    wm = WorkspaceManager(tmp_path)
    provider = ContainerEnvironmentProvider(backend, wm, image="w:t", user="1000:1000")
    rt, model = _runtime(registry, sink, [], provider)
    result = rt.run(make_contract())
    assert result.status is TaskStatus.FAILED
    assert result.failure_report.reason == "environment_error"
    assert model.requests == []
    assert not any((tmp_path / "tasks").rglob("work"))


def test_outputs_survive_worker_destruction(registry, sink, env_parts):
    backend, wm, provider = env_parts

    def write_output(argv):
        out_dirs = list((wm.root / "tasks").rglob("out"))
        (out_dirs[0] / "report.md").write_text("done")
        return ExecResult(exit_code=0)

    backend._handler = write_output
    rt, _ = _runtime(
        registry,
        sink,
        [plan(), call(TERMINAL_TOOL, command="echo done > /out/report.md"), final(summary="x")],
        provider,
    )
    rt.run(make_contract(capability_scope=TERMINAL_SCOPE))
    assert sink.events[-1].payload["retained_outputs"] == ["report.md"]


def test_shared_workspace_mounts_follow_grants(registry, sink, env_parts):
    backend, wm, provider = env_parts
    (wm.root / "shared" / "ledger").mkdir()
    scope = CapabilityScope(
        allowed_tools=frozenset({TERMINAL_TOOL}),
        max_side_effect=SideEffectLevel.MODIFY,
        shared_workspaces=(
            WorkspaceGrant(workspace_id="ledger", mode="read"),
            WorkspaceGrant(workspace_id="drafts", mode="write"),
        ),
    )
    rt, _ = _runtime(registry, sink, [plan(), final(summary="x")], provider)
    rt.run(make_contract(capability_scope=scope))
    mounts = {m.target: m.read_only for m in backend.started[0].mounts}
    assert mounts == {
        "/workspace": False,
        "/out": False,
        "/shared/ledger": True,
        "/shared/drafts": False,
    }


def test_shared_write_needs_modify_ceiling(registry, sink, env_parts):
    _, _, provider = env_parts
    scope = CapabilityScope(
        allowed_tools=frozenset({"search"}),
        max_side_effect=SideEffectLevel.READ,
        shared_workspaces=(WorkspaceGrant(workspace_id="drafts", mode="write"),),
    )
    rt, _ = _runtime(registry, sink, [], provider)
    result = rt.run(make_contract(capability_scope=scope))
    assert result.failure_report.reason == "invalid_scope"


def test_shared_grant_without_environment_rejected(registry, sink):
    scope = CapabilityScope(shared_workspaces=(WorkspaceGrant(workspace_id="x"),))
    rt, _ = _runtime(registry, sink, [], None)
    assert rt.run(make_contract(capability_scope=scope)).failure_report.reason == (
        "environment_unavailable"
    )


def test_tool_restriction_hides_terminal(registry, sink, env_parts):
    from conftest import activate

    _, _, provider = env_parts
    activate(registry, make_definition(name="nterm", tool_restriction=frozenset({"search"})))
    rt, model = _runtime(registry, sink, [plan(), final(summary="x")], provider)
    rt.run(make_contract(agent_definition="nterm"))
    assert TERMINAL_TOOL not in [t.name for t in model.requests[0].tools]


def test_terminal_clamps_timeout_and_output(tmp_path):
    from crowsnest_runtime.execution import TerminalTool

    seen = {}

    class Backend(FakeBackend):
        def exec(self, handle, argv, *, timeout_s, max_output, stdin=None):
            seen.update(timeout=timeout_s, max_output=max_output)
            return ExecResult(exit_code=3, stderr="boom")

    b = Backend()
    h = b.start(_spec(tmp_path))
    tool = TerminalTool(b, h, max_timeout_s=30, max_output=1234)
    r = tool.invoke(TERMINAL_TOOL, {"command": "x", "timeout_seconds": 99999}, "k1")
    assert seen == {"timeout": 30, "max_output": 1234}
    assert not r.ok and r.error == "exit code 3"
    # Same idempotency key: not executed again.
    assert tool.invoke(TERMINAL_TOOL, {"command": "x"}, "k1") is r
    assert not tool.invoke(TERMINAL_TOOL, {"command": "  "}, "k2").ok


def test_host_user_refuses_root(monkeypatch):
    from crowsnest_runtime.execution.environment import host_user

    monkeypatch.setattr(os, "getuid", lambda: 0)
    with pytest.raises(RuntimeError, match="root"):
        host_user()


def test_terminal_python_runs_via_stdin(tmp_path):
    from crowsnest_runtime.execution import PYTHON_TOOL, TerminalTool

    b = FakeBackend()
    h = b.start(_spec(tmp_path))
    tool = TerminalTool(b, h)
    assert {t.name for t in tool.list_tools()} == {TERMINAL_TOOL, PYTHON_TOOL}
    code = "print('it''s quoted \"fine\"')\nfor i in range(2):\n    print(i)\n"
    assert tool.invoke(PYTHON_TOOL, {"code": code}, "k1").ok
    assert b.commands[-1] == ["python3", "-"] and b.stdins[-1] == code
    assert tool.invoke(TERMINAL_TOOL, {"command": "ls"}, "k2").ok
    assert b.commands[-1] == ["sh", "-c", "ls"] and b.stdins[-1] is None
    assert not tool.invoke(PYTHON_TOOL, {"code": "  "}, "k3").ok


def test_new_attempt_reaps_workers_left_by_a_crashed_attempt(env_parts):
    from crowsnest_runtime.core.ports import EnvironmentRequest

    backend, _, provider = env_parts
    crashed = provider.provision(EnvironmentRequest(task_id="t1", attempt_id="a1"))
    other = provider.provision(EnvironmentRequest(task_id="t2", attempt_id="a2"))
    # The first attempt "dies" without closing; the next attempt of t1 cleans up.
    fresh = provider.provision(EnvironmentRequest(task_id="t1", attempt_id="a3"))
    assert crashed is not None
    assert backend.live == {"fake-2", "fake-3"} and backend.destroyed == ["fake-1"]
    fresh.close()
    other.close()
    assert backend.live == set()


# --- worker daemon: rootful or rootless (ADR-47) ------------------------------


class _Daemon(FakeBackend):
    """A backend whose daemon can be replaced or go away between workers."""

    def __init__(self, rootless: bool, daemon_id: str = "ENGINE-A") -> None:
        super().__init__()
        self.rootless = rootless
        self.daemon_id = daemon_id
        self.available = True
        self.asked = 0

    def daemon_identity(self) -> DaemonIdentity:
        self.asked += 1
        if not self.available:
            raise DaemonUnavailable("cannot reach the worker Docker daemon: connection refused")
        return DaemonIdentity(daemon_id=self.daemon_id, rootless=self.rootless)


def _request():
    from crowsnest_runtime.core.ports import EnvironmentRequest

    return EnvironmentRequest(task_id="t-daemon", attempt_id="a" * 32)


def test_rootless_workers_run_as_container_root_only_on_a_verified_rootless_daemon(tmp_path):
    backend = _Daemon(rootless=True)
    provider = ContainerEnvironmentProvider(
        backend, WorkspaceManager(tmp_path / "ws"), image="w:t", daemon="rootless"
    )
    env = provider.provision(_request())
    [spec] = backend.started
    assert spec.user == "0:0" and spec.rootless
    env.close()


@pytest.mark.parametrize(
    "declared, actual, match",
    [
        ("rootless", False, "refusing to run workers as root on the host"),
        ("rootful", True, "set execution.daemon: rootless"),
    ],
)
def test_a_daemon_that_is_not_as_declared_runs_nothing(tmp_path, declared, actual, match):
    backend = _Daemon(rootless=actual)
    provider = ContainerEnvironmentProvider(
        backend,
        WorkspaceManager(tmp_path / "ws"),
        image="w:t",
        daemon=declared,
        user=None if declared == "rootless" else "1000:1000",
    )
    with pytest.raises(BackendError, match=match):
        provider.provision(_request())
    assert backend.started == []


def test_rootless_needs_a_daemon_that_can_be_verified(tmp_path):
    backend = FakeBackend()  # cannot say whether it is rootless
    provider = ContainerEnvironmentProvider(
        backend, WorkspaceManager(tmp_path / "ws"), image="w:t", daemon="rootless"
    )
    with pytest.raises(BackendError, match="cannot verify"):
        provider.provision(_request())
    assert backend.started == []


@pytest.mark.parametrize(
    "user, rootless",
    [("0:0", False), ("0:1000", False), ("1000:0", False), ("1000:1000", True)],
)
def test_worker_spec_never_runs_as_host_root(user, rootless):
    with pytest.raises(ValidationError):
        WorkerSpec(name="w", image="w:t", user=user, rootless=rootless)


def test_rootless_and_a_worker_user_are_exclusive(tmp_path):
    with pytest.raises(ValueError, match="rootless"):
        ContainerEnvironmentProvider(
            FakeBackend(),
            WorkspaceManager(tmp_path / "ws"),
            image="w:t",
            user="1000:1000",
            daemon="rootless",
        )


def _info(daemon_id, options):
    import json

    return json.dumps({"id": daemon_id, "security_options": options}) + "\n"


def test_docker_backend_detects_a_rootless_daemon_and_its_identity():
    import subprocess

    def runner(argv, **_):
        assert argv[1:3] == ["info", "--format"]
        return subprocess.CompletedProcess(
            argv, 0, stdout=_info("ENGINE-A", ["name=seccomp", "name=rootless"])
        )

    backend = DockerBackend(runner=runner)
    assert backend.daemon_identity() == DaemonIdentity(daemon_id="ENGINE-A", rootless=True)
    assert backend.is_rootless()


@pytest.mark.parametrize(
    "rc, stdout",
    [
        (0, '{"id":null,"security_options":null}\n'),  # what an unreachable daemon prints
        (0, "null\n"),
        (1, ""),
        (0, "not json"),
    ],
)
def test_an_unreachable_daemon_is_never_taken_for_a_rootful_one(rc, stdout):
    import subprocess

    def runner(argv, **_):
        return subprocess.CompletedProcess(argv, rc, stdout=stdout, stderr="permission denied")

    with pytest.raises(BackendError, match="cannot reach the worker Docker daemon"):
        DockerBackend(runner=runner).is_rootless()


@pytest.mark.parametrize("daemon_id", [None, "", "  "])
def test_a_daemon_that_does_not_identify_itself_runs_nothing(daemon_id):
    import subprocess

    def runner(argv, **_):
        return subprocess.CompletedProcess(argv, 0, stdout=_info(daemon_id, ["name=rootless"]))

    with pytest.raises(BackendError, match="did not identify itself"):
        DockerBackend(runner=runner).daemon_identity()


def _rootless_provider(tmp_path, backend):
    return ContainerEnvironmentProvider(
        backend, WorkspaceManager(tmp_path / "ws"), image="w:t", daemon="rootless"
    )


def _task(n):
    from crowsnest_runtime.core.ports import EnvironmentRequest

    return EnvironmentRequest(task_id=f"t-{n}", attempt_id=f"{n}" * 32)


def test_the_daemon_is_verified_immediately_before_every_worker(tmp_path):
    backend = _Daemon(rootless=True)
    provider = _rootless_provider(tmp_path, backend)
    for n in range(3):
        before = backend.asked
        provider.provision(_task(n)).close()
        assert backend.asked > before  # never a cached answer


@pytest.mark.parametrize(
    "change, match",
    [
        # another rootless daemon now answers at the socket
        ({"daemon_id": "ENGINE-B"}, "daemon changed since it was verified"),
        # the socket now leads to the host's rootful daemon
        ({"rootless": False, "daemon_id": "ENGINE-ROOT"}, "refusing to run workers as root"),
        # the same engine, but no longer rootless
        ({"rootless": False}, "refusing to run workers as root"),
    ],
)
def test_a_replaced_daemon_runs_no_further_workers(tmp_path, change, match):
    backend = _Daemon(rootless=True)
    provider = _rootless_provider(tmp_path, backend)
    provider.provision(_task(1)).close()
    for key, value in change.items():
        setattr(backend, key, value)
    with pytest.raises(BackendError, match=match):
        provider.provision(_task(2))
    assert len(backend.started) == 1
    # and it stays refused: restoring rootless mode alone does not rebind
    backend.rootless = True
    if "daemon_id" in change:
        with pytest.raises(BackendError, match="daemon changed"):
            provider.provision(_task(3))
        assert len(backend.started) == 1


def test_an_unavailable_daemon_runs_nothing_even_after_a_good_check(tmp_path):
    backend = _Daemon(rootless=True)
    provider = _rootless_provider(tmp_path, backend)
    provider.provision(_task(1)).close()
    backend.available = False
    with pytest.raises(BackendError, match="cannot reach"):
        provider.provision(_task(2))
    assert len(backend.started) == 1
    backend.available = True  # the same daemon back: work resumes
    provider.provision(_task(3)).close()
    assert len(backend.started) == 2


def test_a_daemon_replaced_while_provisioning_starts_no_worker(tmp_path):
    """The last check is right before the worker is created, after reaping and
    input capture, not only when provisioning starts."""
    backend = _Daemon(rootless=True)
    provider = _rootless_provider(tmp_path, backend)
    provider.provision(_task(1)).close()
    reap = backend.reap

    def swap_during_reap(task_id):
        backend.daemon_id = "ENGINE-B"
        return reap(task_id)

    backend.reap = swap_during_reap
    with pytest.raises(BackendError, match="daemon changed"):
        provider.provision(_task(2))
    assert len(backend.started) == 1
    assert not any((tmp_path / "ws").glob("t-2*/**/out"))  # workspace released


def test_check_workers_verify_the_daemon_too(tmp_path):
    # A changed daemon is the infrastructure, not the check: the attempt is
    # deferred (DaemonMismatch is EnvironmentUnavailable), never a failed validation.
    from crowsnest_runtime.core.ports import CheckRun, EnvironmentUnavailable

    backend = _Daemon(rootless=True)
    provider = _rootless_provider(tmp_path, backend)
    env = provider.provision(_task(1))
    code = tmp_path / "check"
    code.mkdir()
    run = CheckRun(
        check_id="c", version=1, code_dir=str(code), command=("true",), stdin="{}", cycle=1
    )
    backend.daemon_id = "ENGINE-B"
    with pytest.raises(EnvironmentUnavailable, match="daemon changed"):
        env.run_check(run)
    assert len(backend.started) == 1
    env.close()


def test_a_socket_redirected_to_another_daemon_is_detected_by_the_docker_backend(tmp_path):
    """End to end through DockerBackend: the socket answers for a different daemon."""
    import subprocess

    answers = iter([("ENGINE-A", True), ("ENGINE-A", True), ("ENGINE-B", True)])
    runs = []

    def runner(argv, **_):
        if argv[1] == "info":
            daemon_id, rootless = next(answers)
            opts = ["name=seccomp"] + (["name=rootless"] if rootless else [])
            return subprocess.CompletedProcess(argv, 0, stdout=_info(daemon_id, opts))
        if argv[1] == "ps":
            return subprocess.CompletedProcess(argv, 0, stdout="")
        if argv[1] == "run":
            runs.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="cid\n")
        return subprocess.CompletedProcess(argv, 0, stdout="")

    provider = _rootless_provider(tmp_path, DockerBackend(runner=runner))
    provider.provision(_task(1)).close()
    with pytest.raises(BackendError, match="ENGINE-A -> ENGINE-B"):
        provider.provision(_task(2))
    assert len(runs) == 1
