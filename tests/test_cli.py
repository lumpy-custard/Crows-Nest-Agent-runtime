"""Standalone CLI and workspace file tools."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from llm_stub import StubServer, completion

from crowsnest_runtime.cli import main
from crowsnest_runtime.execution.files import WorkspaceFiles
from crowsnest_runtime.execution.spec import Mount

ROOT = Path(__file__).resolve().parents[1]

RUNTIME = """
agents_dir: agents
results_dir: results
models:
  - ref: {{provider: gateway, name: logical-model}}
    base_url: {base_url}
    expected_upstream_model: stub/model
    timeout_seconds: 10
"""
AGENT = """
agent: {name: writer, version: 1, model: {provider: gateway, name: logical-model},
        max_side_effect: read}
activation: {approved_by: op, approved_at: 2026-12-02T00:00:00Z, evaluation_evidence: e}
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
