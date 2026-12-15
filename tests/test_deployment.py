"""Production deployment artifacts, Stage A: installed, not activated (ADR-47)."""

from __future__ import annotations

from pathlib import Path

import yaml

from crowsnest_runtime.config import load_config
from crowsnest_runtime.config.loader import ExecutionConfig

ROOT = Path(__file__).resolve().parents[1]
PROD = ROOT / "deploy" / "production" / "runtime.yaml"
COMPOSE = ROOT / "deploy" / "compose.yaml"
VAR = "/var/lib/crowsnest/services/agent-runtime/var"


def test_stage_a_configuration_grants_nothing():
    cfg = load_config(PROD)
    rt = cfg.runtime
    assert len(cfg.agents) == 0  # no definition could run
    assert rt.models == [] and rt.credentials == {}
    integ = rt.integration
    assert integ.backbone is None and integ.capabilities is None
    assert integ.intake.accept_tasks is False and integ.intake.directors == {}
    assert integ.intake.accept_remote_approvals is False
    assert integ.intake.accept_remote_answers is False
    assert rt.policy.max_side_effect.name == "READ"


def test_production_workers_use_a_verified_rootless_daemon():
    ex = load_config(PROD).runtime.execution
    assert ex.backend == "docker" and ex.daemon == "rootless" and ex.user is None
    for path in (ex.workspace_root, load_config(PROD).runtime.service.store.path):
        assert path.startswith(VAR + "/")


def test_at_most_one_task_executes_at_a_time():
    svc = load_config(PROD).runtime.service
    assert svc.max_concurrent == 1 and svc.reserved_for_directors == 0
    command = yaml.safe_load(COMPOSE.read_text())["services"]["runtime"]["command"]
    assert command[command.index("--workers") + 1] == "1"


def test_compose_never_mounts_the_shared_rootful_socket():
    svc = yaml.safe_load(COMPOSE.read_text())["services"]["runtime"]
    volumes = svc["volumes"]
    sources = [v.split(":")[0] if isinstance(v, str) else v["source"] for v in volumes]
    assert not any("docker.sock" in s or s in ("/var/run", "/run") for s in sources)
    # The rootless daemon bind-mounts by host path: same path inside and out.
    assert f"{VAR}:{VAR}:rw" in volumes
    assert "./production:/srv/agent-runtime/config:ro" in volumes


def test_compose_mounts_the_socket_directory_and_never_creates_it():
    """ADR-48: a mounted socket FILE goes stale when the daemon restarts, and a
    missing bind source is created by Docker as a root-owned directory."""
    svc = yaml.safe_load(COMPOSE.read_text())["services"]["runtime"]
    [sock] = [v for v in svc["volumes"] if isinstance(v, dict)]
    assert sock == {
        "type": "bind",
        "source": "${RUNTIME_DOCKER_SOCKET_DIR:?RUNTIME_DOCKER_SOCKET_DIR is required}",
        "target": "/run/crowsnest-docker",
        "read_only": True,
        "bind": {"create_host_path": False},
    }
    assert svc["environment"]["DOCKER_HOST"] == "unix:///run/crowsnest-docker/docker.sock"
    # No short-syntax volume may name a socket path (short syntax creates sources).
    assert all("sock" not in v for v in svc["volumes"] if isinstance(v, str))


def test_readiness_covers_the_worker_daemon_in_production():
    ready = load_config(PROD).runtime.execution.readiness
    assert ready.probe_seconds <= 5 and ready.max_age_seconds <= 30
    test = " ".join(
        yaml.safe_load(COMPOSE.read_text())["services"]["runtime"]["healthcheck"]["test"]
    )
    assert "/ready" in test  # not /health: an unready runtime is reported unhealthy


def test_compose_publishes_nothing_and_keeps_the_hardening():
    svc = yaml.safe_load(COMPOSE.read_text())["services"]["runtime"]
    assert "ports" not in svc and "networks" not in svc
    assert svc["network_mode"] == "none"  # Stage A: no network, no egress
    assert svc["read_only"] is True and svc["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in svc["security_opt"]
    assert svc["user"].startswith("${RUNTIME_UID:?")
    assert "privileged" not in svc


def test_rootless_and_an_explicit_worker_user_cannot_be_combined():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="rootless"):
        ExecutionConfig(backend="docker", daemon="rootless", user="1000:1000")
