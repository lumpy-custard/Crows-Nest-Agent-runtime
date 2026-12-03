"""``crowsnest-runtime serve`` as a real process, configured from YAML (ADR-41)."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from uuid import uuid4

import pytest
from conftest import sign_off_agent_file
from crowsnest_fakes import FakeBackbone
from llm_stub import StubServer, completion

ROOT = Path(__file__).resolve().parents[1]

RUNTIME = """
agents_dir: agents
results_dir: results
service: {{store: {{path: state/rt.db}}, lease_seconds: 30}}
credentials:
  backbone-token: {{file: secrets/backbone-token}}
models:
  - ref: {{provider: gateway, name: logical-model}}
    base_url: {llm}
    expected_upstream_model: stub/model
    timeout_seconds: 10
integration:
  backbone:
    endpoint: {{base_url: {backbone}, bearer_credential: backbone-token}}
  intake:
    port: {port}
    directors: {{interface-agent-penny: penny}}
"""
AGENT = """
agent: {name: writer, version: 1, model: {provider: gateway, name: logical-model},
        max_side_effect: read}
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait(predicate, timeout=30.0, what="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except OSError:
            pass
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


def test_serve_end_to_end(tmp_path):
    replies = [
        {"kind": "plan", "plan": ["greet"]},
        {"kind": "final", "deliverables": {"greeting": "hello from the runtime"}},
    ]
    port = _free_port()
    with (
        StubServer(lambda body: (200, completion(json.dumps(replies.pop(0))), {})) as llm,
        FakeBackbone() as bb,
    ):
        (tmp_path / "agents").mkdir()
        (tmp_path / "agents" / "writer.yaml").write_text(AGENT)
        sign_off_agent_file(tmp_path / "agents" / "writer.yaml")
        (tmp_path / "secrets").mkdir()
        token = tmp_path / "secrets" / "backbone-token"
        token.write_text("rendered-by-vault\n")
        token.chmod(0o600)
        (tmp_path / "runtime.yaml").write_text(
            RUNTIME.format(llm=llm.base_url, backbone=bb.url, port=port)
        )
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        proc = subprocess.Popen(
            [sys.executable, "-m", "crowsnest_runtime", "serve", "-c", "runtime.yaml"],
            cwd=tmp_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            base = f"http://127.0.0.1:{port}"
            _wait(lambda: urllib.request.urlopen(base + "/ready").status == 200, what="ready")
            task_id = str(uuid4())
            contract = {
                "task_id": task_id,
                "director_id": "penny",
                "agent_definition": "writer",
                "agent_definition_version": 1,
                "objective": "Say hello.",
                "deliverables": [{"name": "greeting"}],
                "completion_criteria": ["A greeting is returned."],
            }
            delivery = {
                "event_id": str(uuid4()),
                "event_type": "agent-runtime.task.requested",
                "sequence_id": 1,
                "source_service": "interface-agent-penny",
                "classification": "internal",
                "contains_pii": False,
                "payload": {"contract": contract},
                "metadata": {},
            }
            req = urllib.request.Request(
                base + "/v1/deliveries",
                data=json.dumps(delivery).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                assert json.loads(resp.read())["outcome"] == "accepted"

            def completed():
                return [
                    e
                    for e in bb.of("agent-runtime.task.completed")
                    if e["subject"]["id"] == task_id
                ]

            _wait(lambda: completed(), what="completion published to Backbone")
            assert completed()[0]["payload"]["deliverables"] == {
                "greeting": "hello from the runtime"
            }
            assert bb.rejected == []
            assert all(h.get("Authorization") == "Bearer rendered-by-vault" for h in bb.headers)
            assert "rendered-by-vault" not in json.dumps(bb.events + bb.traces)
        finally:
            proc.send_signal(signal.SIGTERM)
            try:
                out, err = proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
        assert proc.returncode == 0, err[-2000:]
        assert "serving: 1 worker(s)" in err and "stopping" in err
        assert "rendered-by-vault" not in out + err


@pytest.mark.parametrize(
    "snippet, match",
    [
        ("integration: {backbone: {endpoint: {base_url: 'ftp://x'}}}", "http"),
        ("integration: {intake: {directors: {a: b}, typo: 1}}", "typo"),
        (
            "integration: {capabilities: {tools: "
            "[{tool: t, service: s, capability: c.d, description: d}]}}",
            "unknown services",
        ),
        ("credentials: {x: {file: /f, mode: 1}}", "mode"),
    ],
)
def test_integration_config_is_strict(tmp_path, snippet, match):
    from crowsnest_runtime.config import ConfigError, load_config

    (tmp_path / "runtime.yaml").write_text("agents_dir: null\n" + snippet + "\n")
    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path / "runtime.yaml")


def test_shipped_crowsnest_example_loads():
    from crowsnest_runtime.config import load_config

    cfg = load_config(ROOT / "examples" / "crowsnest" / "runtime.yaml")
    integ = cfg.runtime.integration
    assert integ.intake.accept_remote_approvals is False
    assert integ.backbone.security.internet_egress is False
    assert [t.side_effect.name for t in integ.capabilities.tools] == ["READ", "PREPARE"]
