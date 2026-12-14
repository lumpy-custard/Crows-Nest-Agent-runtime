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
    assert not any(v.split(":")[0] in ("/var/run/docker.sock", "/run/docker.sock") for v in volumes)
    assert "${RUNTIME_DOCKER_SOCKET:?RUNTIME_DOCKER_SOCKET is required}:/run/docker.sock" in volumes
    # The rootless daemon bind-mounts by host path: same path inside and out.
    assert f"{VAR}:{VAR}:rw" in volumes
    assert "./production:/srv/agent-runtime/config:ro" in volumes


def test_compose_publishes_nothing_and_keeps_the_hardening():
    svc = yaml.safe_load(COMPOSE.read_text())["services"]["runtime"]
    assert "ports" not in svc and "networks" not in svc
    assert svc["read_only"] is True and svc["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in svc["security_opt"]
    assert svc["user"].startswith("${RUNTIME_UID:?")
    assert "privileged" not in svc


def test_rootless_and_an_explicit_worker_user_cannot_be_combined():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="rootless"):
        ExecutionConfig(backend="docker", daemon="rootless", user="1000:1000")
