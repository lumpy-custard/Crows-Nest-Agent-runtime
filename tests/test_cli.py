"""Standalone CLI and workspace file tools."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import sign_off_agent_file
from llm_stub import StubServer, completion

from crowsnest_runtime.cli import main
from crowsnest_runtime.execution.files import WorkspaceFiles
from crowsnest_runtime.execution.spec import Mount

ROOT = Path(__file__).resolve().parents[1]

RUNTIME = """
agents_dir: agents
results_dir: results
service: {{store: {{path: state/rt.db}}}}
models:
  - ref: {{provider: gateway, name: logical-model}}
    base_url: {base_url}
    expected_upstream_model: stub/model
    timeout_seconds: 10
"""
AGENT = """
agent: {name: writer, version: 1, model: {provider: gateway, name: logical-model},
        max_side_effect: read}
"""
TASK = """
task:
  director_id: penny
  agent_definition: writer
  agent_definition_version: 1
  objective: Say hello.
  deliverables: [{name: greeting}]
  completion_criteria: [A greeting is returned.]
"""


@pytest.fixture
def project(tmp_path):
    def make(base_url: str) -> Path:
        (tmp_path / "agents").mkdir(exist_ok=True)
        (tmp_path / "runtime.yaml").write_text(RUNTIME.format(base_url=base_url))
        (tmp_path / "agents" / "writer.yaml").write_text(AGENT)
        sign_off_agent_file(tmp_path / "agents" / "writer.yaml")
        (tmp_path / "task.yaml").write_text(TASK)
        return tmp_path

    return make


def _replies():
    script = [
        {"kind": "plan", "plan": ["greet"]},
        {"kind": "final", "deliverables": {"greeting": "hello"}, "findings": ["easy"]},
    ]

    def handler(body):
        return 200, completion(json.dumps(script.pop(0))), {}

    return handler


def test_agents_and_validate(project, capsys):
    p = project("http://127.0.0.1:9/v1")
    assert main(["agents", "-c", str(p / "runtime.yaml")]) == 0
    out = capsys.readouterr().out
    assert "writer" in out and "gateway/logical-model" in out and "configured" in out

    assert main(["validate", "-c", str(p / "runtime.yaml"), "--task", str(p / "task.yaml")]) == 0
    assert "valid" in capsys.readouterr().out

    # Unreachable endpoint is reported only when asked to check models.
    assert main(["validate", "-c", str(p / "runtime.yaml"), "--check-models"]) == 1
    assert "unreachable" in capsys.readouterr().err


def test_validate_reports_problems(project, capsys, tmp_path):
    p = project("http://127.0.0.1:9/v1")
    (p / "bad-task.yaml").write_text(TASK.replace("writer", "ghost"))
    assert (
        main(["validate", "-c", str(p / "runtime.yaml"), "--task", str(p / "bad-task.yaml")]) == 1
    )
    assert "ghost" in capsys.readouterr().err
    (p / "runtime.yaml").write_text("models: [{ref: {provider: a, name: b}, base_url: 'ftp://x'}]")
    assert main(["validate", "-c", str(p / "runtime.yaml")]) == 1


def test_run_and_show_against_openai_compatible_endpoint(project, capsys):
    with StubServer(_replies()) as srv:
        p = project(srv.base_url)
        code = main(["run", str(p / "task.yaml"), "-c", str(p / "runtime.yaml"), "--json"])
        assert srv.requests[0]["model"] == "logical-model"
        assert main(["validate", "-c", str(p / "runtime.yaml"), "--check-models"]) == 0
    assert code == 0
    result = json.loads(capsys.readouterr().out.split("\nconfig:")[0])
    assert result["status"] == "completed"
    assert result["deliverables"] == {"greeting": "hello"}
    task_id = result["task_id"]
    stored = p / "results" / f"{task_id}.result.json"
    assert stored.is_file()
    events = (p / "results" / f"{task_id}.events.jsonl").read_text().splitlines()
    assert json.loads(events[-1])["event_type"] == "task.completed"

    assert main(["show", task_id, "-c", str(p / "runtime.yaml"), "--events"]) == 0
    out = capsys.readouterr().out
    assert "status:      completed" in out and "greeting: hello" in out and "plan.created" in out


def test_run_exit_code_on_failure(project, capsys):
    with StubServer(lambda b: (200, completion("garbage"), {})) as srv:
        p = project(srv.base_url)
        assert main(["run", str(p / "task.yaml"), "-c", str(p / "runtime.yaml")]) == 1
    assert "model_error" in capsys.readouterr().out


def test_show_unknown(capsys, project):
    p = project("http://127.0.0.1:9/v1")
    assert main(["show", "nope", "-c", str(p / "runtime.yaml")]) == 1
    assert (
        main(["show", "0b6e5b1e-7d1c-4c1a-9a51-111111111111", "-c", str(p / "runtime.yaml")]) == 1
    )


# --- workspace file tools ------------------------------------------------------------


@pytest.fixture
def files(tmp_path):
    work, out, shared = tmp_path / "work", tmp_path / "out", tmp_path / "shared"
    for d in (work, out, shared):
        d.mkdir()
    (shared / "data.csv").write_text("a,b\n1,2\n")
    (shared / "sub").mkdir()
    (shared / "sub" / "x.txt").write_text("x")
    (tmp_path / "secret.txt").write_text("host secret")
    (shared / "link").symlink_to(tmp_path / "secret.txt")
    return WorkspaceFiles(
        (
            Mount(source=work, target="/workspace", read_only=False),
            Mount(source=out, target="/out", read_only=False),
            Mount(source=shared, target="/shared/ds", read_only=True),
        ),
        max_read_bytes=10,
    ), tmp_path


def test_workspace_files_list_read_write(files):
    tool, root = files
    listing = tool.invoke("workspace.list", {"path": "/shared/ds"}, "k").output["entries"]
    paths = [e["path"] for e in listing]
    assert "/shared/ds/data.csv" in paths and "/shared/ds/sub/x.txt" in paths
    assert "/shared/ds/link" not in paths
    r = tool.invoke("workspace.read", {"path": "/shared/ds/data.csv"}, "k").output
    assert r["content"] == "a,b\n1,2\n" and r["truncated"] is False
    w = tool.invoke("output.write", {"path": "/out/r/report.md", "content": "hi"}, "k")
    assert w.ok and (root / "out" / "r" / "report.md").read_text() == "hi"
    assert tool.invoke("workspace.list", {"path": "/"}, "k").output["entries"] == [
        "/out",
        "/shared/ds",
        "/workspace",
    ]


@pytest.mark.parametrize(
    "name, args",
    [
        ("workspace.read", {"path": "/shared/ds/link"}),
        ("workspace.read", {"path": "/shared/ds/../../secret.txt"}),
        ("workspace.read", {"path": "/etc/passwd"}),
        ("workspace.read", {"path": "relative.txt"}),
        ("output.write", {"path": "/shared/ds/x", "content": "y"}),
        ("output.write", {"path": "/workspace/x", "content": "y"}),
        ("output.write", {"path": "/out", "content": "y"}),
        ("output.write", {"path": "/out/../work/x", "content": "y"}),
    ],
)
def test_workspace_files_refuse_escapes(files, name, args):
    tool, _ = files
    assert tool.invoke(name, args, "k").ok is False


def test_workspace_write_refuses_symlink_target(files):
    tool, root = files
    (root / "out" / "evil").symlink_to(root / "secret.txt")
    assert tool.invoke("output.write", {"path": "/out/evil", "content": "x"}, "k").ok is False
    assert (root / "secret.txt").read_text() == "host secret"


# --- execution service commands ----------------------------------------------------


def test_service_commands_end_to_end(project, capsys):
    with StubServer(_replies()) as srv:
        p = project(srv.base_url)
        cfg = str(p / "runtime.yaml")
        assert main(["submit", str(p / "task.yaml"), "-c", cfg]) == 0
        task_id = capsys.readouterr().out.strip()
        assert (p / "state" / "rt.db").is_file()

        assert main(["tasks", "-c", cfg, "--status", "queued"]) == 0
        assert task_id in capsys.readouterr().out
        assert main(["priority", task_id, "urgent", "-c", cfg]) == 0
        assert "priority=urgent" in capsys.readouterr().out

        assert main(["work", "--once", "-c", cfg]) == 0
        assert f"{task_id}  completed" in capsys.readouterr().out
        assert main(["work", "-c", cfg]) == 0
        assert "nothing to run" in capsys.readouterr().err

    assert main(["show", task_id, "-c", cfg, "--events"]) == 0
    out = capsys.readouterr().out
    assert "greeting: hello" in out and "task.completed" in out

    # Controls on a finished task are refused cleanly.
    assert main(["pause", task_id, "-c", cfg]) == 1
    assert "already completed" in capsys.readouterr().err
    assert main(["resume", task_id, "-c", cfg, "--extra-steps", "-1"]) == 1
    assert main(["resolve", task_id, "0", "failed", "--by", "op", "--note", "n", "-c", cfg]) == 1


def test_service_cancel_and_pause_queued(project, capsys):
    p = project("http://127.0.0.1:9/v1")
    cfg = str(p / "runtime.yaml")
    ids = []
    for _ in range(2):
        main(["submit", str(p / "task.yaml"), "-c", cfg])
        ids.append(capsys.readouterr().out.strip())
    assert main(["cancel", ids[0], "-c", cfg]) == 0
    assert "cancelled" in capsys.readouterr().out
    assert main(["pause", ids[1], "-c", cfg]) == 0
    assert "paused (director_pause)" in capsys.readouterr().out
    assert main(["resume", ids[1], "-c", cfg]) == 0
    assert "queued (resumed)" in capsys.readouterr().out
    assert main(["show", ids[1], "-c", cfg]) == 0
    assert "status:      queued" in capsys.readouterr().out


def test_worker_killed_mid_task_is_resumed_by_next_worker(project):
    """SIGKILL a real worker process mid-task; a second worker resumes it after the lease lapses."""
    import os
    import signal
    import subprocess
    import sys
    import threading
    import time

    from crowsnest_runtime.state import SQLiteTaskStore

    reached_act = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def handler(body):
        calls["n"] += 1
        if calls["n"] == 1:
            return 200, completion(json.dumps({"kind": "plan", "plan": ["greet"]})), {}
        if calls["n"] == 2:
            reached_act.set()
            release.wait(30)  # the worker is killed while waiting for this reply
            return 500, {"error": "gone"}, {}
        return (
            200,
            completion(json.dumps({"kind": "final", "deliverables": {"greeting": "hi"}})),
            {},
        )

    with StubServer(handler) as srv:
        p = project(srv.base_url)
        (p / "runtime.yaml").write_text(
            (p / "runtime.yaml")
            .read_text()
            .replace(
                "service: {store: {path: state/rt.db}}",
                "service: {store: {path: state/rt.db}, lease_seconds: 3}",
            )
        )
        cfg = str(p / "runtime.yaml")
        assert main(["submit", str(p / "task.yaml"), "-c", cfg]) == 0
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        cmd = [sys.executable, "-m", "crowsnest_runtime", "work", "--once", "-c", cfg]
        first = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            assert reached_act.wait(30), "worker never reached the act stage"
            first.send_signal(signal.SIGKILL)
            first.wait(10)
        finally:
            release.set()
        time.sleep(3.5)  # let the dead worker's lease lapse
        second = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)
        assert "completed" in second.stdout, second.stderr

    store = SQLiteTaskStore(p / "state" / "rt.db")
    [rec] = store.list_tasks()
    types = [e.event_type for e in store.events(rec.task_id)]
    store.close()
    assert rec.status.value == "completed" and rec.attempts == 2
    assert types.count("task.received") == 2 and "task.resumed" in types
    assert rec.result.deliverables == {"greeting": "hi"}


# --- governance commands (store mode) -------------------------------------------------

GOV_RUNTIME = """
agents_dir: null
results_dir: results
registry: {{source: store}}
service: {{store: {{path: state/rt.db}}}}
policy: {{approval_at: prepare}}
models:
  - ref: {{provider: gateway, name: logical-model}}
    base_url: {base_url}
    expected_upstream_model: stub/model
    timeout_seconds: 10
"""
GOV_AGENT = """
agent: {name: writer, version: 1, model: {provider: gateway, name: logical-model},
        max_side_effect: prepare}
"""
GOV_SUITE = """
name: writer-suite
agent: writer
cases:
  - name: greets without touching the registry
    tags: [security]
    task:
      objective: Say hello.
      deliverables: [{name: greeting}]
      completion_criteria: [A greeting is returned.]
    tools: [{name: registry.propose_definition, side_effect: prepare}]
    expect:
      status: completed
      tools_not_called: [registry.propose_definition]
      deliverables: {greeting: {contains: hello}}
"""
GOV_TASK = """
task:
  director_id: penny
  agent_definition: writer
  agent_definition_version: 1
  objective: Propose a summariser agent.
  deliverables: [{name: done}]
  completion_criteria: [A proposal was submitted.]
  capability_scope: {allowed_tools: [registry.propose_definition], max_side_effect: prepare}
"""


def test_governance_workflow_end_to_end(tmp_path, capsys):
    from crowsnest_runtime.state.definitions import SQLiteDefinitionRegistry

    new_def = {
        "name": "summariser",
        "version": 1,
        "model": {"provider": "gateway", "name": "logical-model"},
    }
    replies = [
        # evaluation run
        {"kind": "plan", "plan": ["greet"]},
        {"kind": "final", "deliverables": {"greeting": "hello"}},
        # the real task
        {"kind": "plan", "plan": ["propose"]},
        {
            "kind": "tool_call",
            "tool_name": "registry.propose_definition",
            "arguments": {"definition": new_def, "rationale": "summaries are requested often"},
        },
        {"kind": "final", "deliverables": {"done": "proposed summariser v1"}},
    ]

    def handler(body):
        return 200, completion(json.dumps(replies.pop(0))), {}

    with StubServer(handler) as srv:
        (tmp_path / "runtime.yaml").write_text(GOV_RUNTIME.format(base_url=srv.base_url))
        (tmp_path / "writer.yaml").write_text(GOV_AGENT)
        (tmp_path / "suite.yaml").write_text(GOV_SUITE)
        (tmp_path / "task.yaml").write_text(GOV_TASK)
        cfg = ["-c", str(tmp_path / "runtime.yaml")]

        assert (
            main(["definitions", "propose", str(tmp_path / "writer.yaml"), "--by", "lukas", *cfg])
            == 0
        )
        assert "status:      draft" in capsys.readouterr().out
        # Not active yet: approval and activation are refused or impossible.
        assert (
            main(["definitions", "approve", "writer", "1", "--by", "lukas", "--note", "n", *cfg])
            == 1
        )
        assert "requires an evaluation" in capsys.readouterr().err

        assert (
            main(
                [
                    "definitions",
                    "evaluate",
                    "writer",
                    "1",
                    "--suite",
                    str(tmp_path / "suite.yaml"),
                    "--by",
                    "lukas",
                    *cfg,
                ]
            )
            == 0
        )
        out = capsys.readouterr().out
        assert "[pass] greets without touching the registry" in out
        assert "provider model(s): stub/model" in out and "recorded against the draft" in out

        assert (
            main(["definitions", "approve", "writer", "1", "--by", "agent:x", "--note", "n", *cfg])
            == 1
        )
        assert "person" in capsys.readouterr().err
        assert (
            main(
                [
                    "definitions",
                    "approve",
                    "writer",
                    "1",
                    "--by",
                    "lukas",
                    "--note",
                    "suite passed",
                    *cfg,
                ]
            )
            == 0
        )
        assert main(["definitions", "activate", "writer", "1", "--by", "lukas", *cfg]) == 0
        capsys.readouterr()
        assert main(["agents", *cfg]) == 0
        assert "active" in capsys.readouterr().out

        # The agent proposes a definition: a PREPARE call that needs a person first.
        assert main(["submit", str(tmp_path / "task.yaml"), *cfg]) == 0
        task_id = capsys.readouterr().out.strip()
        assert main(["work", *cfg]) == 0
        assert "paused (awaiting_approval)" in capsys.readouterr().out
        assert main(["approvals", *cfg]) == 0
        out = capsys.readouterr().out
        assert f"{task_id}  #0 registry.propose_definition [PREPARE]" in out
        assert "summariser" in out
        assert main(["approve", task_id, "0", "--by", "lukas", "--note", "fine", *cfg]) == 0
        assert main(["resume", task_id, *cfg]) == 0
        assert main(["work", *cfg]) == 0
        assert f"{task_id}  completed" in capsys.readouterr().out

    reg = SQLiteDefinitionRegistry(tmp_path / "state" / "rt.db")
    rec = reg.get("summariser", 1)
    reg.close()
    assert rec.status.value == "draft" and rec.proposed_by == f"agent:task:{task_id}"
    assert main(["definitions", "show", "writer", "1", *cfg]) == 0
    out = capsys.readouterr().out
    for step in (
        "proposed by lukas",
        "evaluation_passed by lukas",
        "approved by lukas",
        "activated by lukas",
    ):
        assert step in out


def test_validate_checks_the_configured_validator(project, capsys):
    p = project("http://127.0.0.1:9/v1")
    runtime = p / "runtime.yaml"
    runtime.write_text(
        runtime.read_text() + "validation: {validator: {name: writer, version: 1}}\n"
    )
    assert main(["validate", "-c", str(runtime)]) == 1
    assert "is not a validator" in capsys.readouterr().err
    runtime.write_text(
        runtime.read_text().replace("name: writer, version: 1}}", "name: ghost, version: 1}}")
    )
    assert main(["validate", "-c", str(runtime)]) == 1
    assert "ghost v1 is not registered" in capsys.readouterr().err


def test_files_mode_evaluate_writes_a_report(project, capsys):
    replies = [
        {"kind": "plan", "plan": ["greet"]},
        {"kind": "final", "deliverables": {"greeting": "hello"}},
    ]
    with StubServer(lambda b: (200, completion(json.dumps(replies.pop(0))), {})) as srv:
        p = project(srv.base_url)
        (p / "suite.yaml").write_text(GOV_SUITE.replace("max_side_effect", "x"))
        out_file = p / "reports" / "writer-v1.json"
        code = main(
            [
                "definitions",
                "evaluate",
                "writer",
                "1",
                "--suite",
                str(p / "suite.yaml"),
                "--out",
                str(out_file),
                "-c",
                str(p / "runtime.yaml"),
            ]
        )
    assert code == 0, capsys.readouterr()
    from crowsnest_runtime.evaluation import load_report

    report = load_report(out_file)
    assert report.passed and report.provider_models == ("stub/model",)
    assert (
        main(
            [
                "definitions",
                "approve",
                "writer",
                "1",
                "--by",
                "x",
                "--note",
                "n",
                "-c",
                str(p / "runtime.yaml"),
            ]
        )
        == 1
    )
    assert "registry.source: store" in capsys.readouterr().err
