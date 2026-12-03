"""The runtime's Crows Nest service contract (ADR-41).

Event fixtures are generated from the real envelope builder and request models
and must match the files the Backbone compatibility runner reads. Regenerate
with ``CROWSNEST_REGENERATE_FIXTURES=1 python3 -m pytest tests/test_service_contract.py``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
import yaml
from crowsnest_fakes import backbone_ref

from crowsnest_runtime.core.contracts import Event
from crowsnest_runtime.integration.backbone import PUBLISHED, BackboneConfig, EnvelopeBuilder
from crowsnest_runtime.integration.http import EndpointConfig
from crowsnest_runtime.integration.intake import (
    APPROVAL_DECIDED,
    CONSUMED,
    CONTROL_REQUESTED,
    INPUT_PROVIDED,
    TASK_REQUESTED,
    ApprovalDecided,
    ControlRequest,
    InputProvided,
    TaskRequest,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "contract_fixtures" / "events"
T = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
TASK = UUID("00000000-0000-4000-8000-0000000000aa")
CORR = UUID("00000000-0000-4000-8000-0000000000cc")
ATTEMPT = "00000000-0000-4000-8000-0000000000ee"

PRODUCED_PAYLOADS = {
    "task.started": {
        "attempt_id": ATTEMPT,
        "model": "local/example-model@1",
        "role": "specialist",
        "executable_tools": ["search"],
        "max_side_effect": "READ",
    },
    "task.completed": {
        "attempt_id": ATTEMPT,
        "validation_status": "passed",
        "deliverables": {"summary": "12 invoices, 4 discrepancies [doc-1]."},
        "findings": [],
        "usage": {"steps": 3, "tool_calls": 1, "model_tokens": 900},
    },
    "task.failed": {
        "attempt_id": ATTEMPT,
        "reason": "validation_failed",
        "detail": "deliverable summary is missing",
        "resumable": False,
        "completed_effects": [],
        "uncertain_effects": [],
        "pending_approvals": [],
        "pending_inputs": [],
        "outstanding_issues": ["deliverable summary is missing"],
        "usage": {"steps": 5},
    },
    "task.cancelled": {
        "attempt_id": ATTEMPT,
        "reason": "cancelled",
        "detail": "cancelled on request",
        "resumable": False,
        "completed_effects": ["search#0"],
        "uncertain_effects": [],
        "pending_approvals": [],
        "pending_inputs": [],
        "outstanding_issues": [],
        "usage": {"steps": 2},
    },
    "task.paused": {
        "attempt_id": ATTEMPT,
        "reason": "awaiting_approval",
        "detail": "'write_note' (action 1) needs human approval",
        "resumable": True,
        "completed_effects": ["search#0"],
        "uncertain_effects": [],
        "pending_approvals": ["write_note#1"],
        "pending_inputs": [],
        "outstanding_issues": [],
        "usage": {"steps": 3},
    },
    "task.rejected": {
        "reason": "definition_unavailable",
        "detail": "researcher v9 is not registered",
    },
    "approval.requested": {
        "tool": "write_note",
        "sequence": 1,
        "side_effect": "MODIFY",
        "arguments": {"text": "flag INV-7"},
        "reason": "MODIFY needs approval",
    },
    "human_input.requested": {
        "tool": "human.request",
        "sequence": 2,
        "question": {"question": "Which quarter?", "options": ["Q3", "Q4"]},
    },
    "request.rejected": {
        "request_event_id": "00000000-0000-4000-8000-000000000101",
        "request_type": "agent-runtime.task.requested",
        "source_service": "interface-agent-penny",
        "reason": "invalid request: contract.deliverables: Field required",
    },
}

CONTRACT = {
    "task_id": str(TASK),
    "correlation_id": str(CORR),
    "director_id": "penny",
    "agent_definition": "researcher",
    "agent_definition_version": 1,
    "objective": "Summarise the synthetic reconciliation dataset.",
    "deliverables": [{"name": "summary"}],
    "completion_criteria": ["Every claim cites a source."],
    "capability_scope": {"allowed_tools": ["search"], "max_side_effect": "read"},
}
CONSUMED_PAYLOADS = {
    TASK_REQUESTED: (TaskRequest, {"contract": CONTRACT, "capacity_class": "standard"}),
    CONTROL_REQUESTED: (
        ControlRequest,
        {"task_id": str(TASK), "action": "resume", "extra_steps": 5},
    ),
    INPUT_PROVIDED: (
        InputProvided,
        {"task_id": str(TASK), "sequence": 2, "answer": "Q3", "answered_by": "user:operator"},
    ),
    APPROVAL_DECIDED: (
        ApprovalDecided,
        {
            "task_id": str(TASK),
            "sequence": 1,
            "approved": True,
            "decided_by": "user:operator",
            "note": "Checked.",
        },
    ),
}


class _Clock:
    def now(self):
        return T


def _fixture_name(event_type: str) -> str:
    return f"{event_type.replace('.', '-')}-v1.json"


def build_fixtures() -> dict[str, dict]:
    cfg = BackboneConfig(endpoint=EndpointConfig(base_url="http://backbone.invalid"))
    builder = EnvelopeBuilder(cfg, _Clock())
    out: dict[str, dict] = {}
    for i, (runtime_type, payload) in enumerate(PRODUCED_PAYLOADS.items()):
        event = Event(
            event_id=UUID(f"00000000-0000-4000-8000-{i + 1:012d}"),
            task_id=TASK,
            correlation_id=CORR,
            actor_id="agent:researcher@v1"
            if runtime_type != "request.rejected"
            else "agent-runtime:intake",
            timestamp=T,
            sequence=i,
            event_type=runtime_type,
            payload=payload,
        )
        envelope = builder.envelope(event, builder.payload(event))
        out[_fixture_name(PUBLISHED[runtime_type])] = envelope
    for j, (event_type, (_, payload)) in enumerate(CONSUMED_PAYLOADS.items()):
        out[_fixture_name(event_type)] = {
            "event_id": f"00000000-0000-4000-8000-{j + 101:012d}",
            "event_type": event_type,
            "event_version": 1,
            "occurred_at": "2026-12-03T09:00:00Z",
            "recorded_at": "2026-12-03T09:00:01Z",
            "trace_id": str(CORR),
            "correlation_id": str(CORR),
            "source": {"service": "interface-agent-penny", "trust_zone": "restricted"},
            "subject": {"type": "agent-runtime.task", "id": str(TASK)},
            "security": {
                "classification": "internal",
                "contains_pii": False,
                "internet_egress": False,
            },
            "payload": payload,
        }
    return out


def test_fixtures_match_the_code():
    built = build_fixtures()
    if os.environ.get("CROWSNEST_REGENERATE_FIXTURES") == "1":
        FIXTURES.mkdir(parents=True, exist_ok=True)
        for name, doc in built.items():
            (FIXTURES / name).write_text(json.dumps(doc, indent=2) + "\n")
    on_disk = {p.name: json.loads(p.read_text()) for p in FIXTURES.glob("*.json")}
    assert on_disk == built


def test_consumed_fixtures_are_accepted_by_the_intake_models():
    for event_type, (model, payload) in CONSUMED_PAYLOADS.items():
        model.model_validate(payload)
        assert event_type in CONSUMED


def test_manifest_declares_exactly_what_the_code_does():
    manifest = yaml.safe_load((ROOT / "service.yaml").read_text())
    events = manifest["spec"]["events"]
    assert sorted(events["emits"]) == sorted(PUBLISHED.values())
    assert sorted(events["consumes"]) == sorted(CONSUMED)
    contract_tests = json.loads((ROOT / "service-contract-tests.json").read_text())
    declared = {(e["direction"], e["type"]) for e in contract_tests["events"]}
    assert declared == {("produces", t) for t in PUBLISHED.values()} | {
        ("consumes", t) for t in CONSUMED
    }


@pytest.mark.skipif(
    os.environ.get("CROWSNEST_CERTIFY") != "1" or backbone_ref() is None,
    reason="opt-in: make certify (needs a Backbone checkout)",
)
def test_backbone_compatibility_runner():
    """Backbone's own build-time checker, run read-only against this repository."""
    tool = backbone_ref() / "tools" / "test-service"
    env = {k: v for k, v in os.environ.items() if k != "CROWSNEST_CERTIFY"}
    proc = subprocess.run(
        [sys.executable, str(tool), str(ROOT)], capture_output=True, text=True, env=env, timeout=900
    )
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    assert "COMPATIBLE" in proc.stdout
