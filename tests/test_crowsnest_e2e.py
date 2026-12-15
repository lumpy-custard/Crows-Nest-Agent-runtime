"""Phase 5 exit gate, end to end over HTTP (ADR-41).

A director (simulated by posting Backbone deliveries exactly as the Backbone
delivery worker does) delegates work to the runtime running as a service. The
runtime publishes milestones to a Backbone that enforces the real envelope and
trace schemas, and calls Librarian through a Broker. Covered: delegation,
retrieval, recovery after a worker dies, validation correction, escalation
for approval, a question to a person, and cancellation. Each scenario's
evidence is what reached Backbone, not internal state alone.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from typing import Any
from uuid import UUID, uuid4

import pytest
from conftest import MODEL, call, final, make_contract, plan
from crowsnest_fakes import FakeBackbone, FakeServices

from crowsnest_runtime import AgentRuntime, CapabilityScope, SideEffectLevel, TaskStatus
from crowsnest_runtime.adapters.human import HUMAN_REQUEST_TOOL, HumanRequestTool
from crowsnest_runtime.adapters.models import FixedModelRouter
from crowsnest_runtime.core.contracts import Deliverable
from crowsnest_runtime.core.ports import ModelResponse
from crowsnest_runtime.integration.backbone import BackboneConfig, BackbonePublisher
from crowsnest_runtime.integration.capabilities import (
    CapabilitiesConfig,
    ServiceCapabilityTools,
    correlation_lookup,
)
from crowsnest_runtime.integration.http import EndpointConfig
from crowsnest_runtime.integration.intake import (
    CONTROL_REQUESTED,
    INPUT_PROVIDED,
    TASK_REQUESTED,
    DeliveryHandler,
    IntakeConfig,
    make_server,
)
from crowsnest_runtime.integration.server import RuntimeServer
from crowsnest_runtime.policy.gate import GlobalPolicy
from crowsnest_runtime.service import ExecutionService, ServiceSettings, StoreEventSink
from crowsnest_runtime.state import SQLiteTaskStore

PENNY = "interface-agent-penny"
TOOLS = frozenset({"search", "write_note", "librarian.claim.search", HUMAN_REQUEST_TOOL})


class PerTaskModel:
    """Replays a separate script per task, chosen by a marker in the objective."""

    def __init__(self, scripts: dict[str, list[Any]]) -> None:
        self.scripts = {k: list(v) for k, v in scripts.items()}
        self.lock = threading.Lock()
        self.seen: dict[str, list[Any]] = {k: [] for k in scripts}

    def complete(self, request) -> ModelResponse:
        text = "\n".join(m.content for m in request.messages if m.trusted)
        with self.lock:
            for marker, script in self.scripts.items():
                if f"[{marker}]" in text:
                    self.seen[marker].append(request)
                    step = script.pop(0)
                    break
            else:
                raise RuntimeError("no script for this task")
        if isinstance(step, Exception):
            raise step
        return step(request) if callable(step) else step


def _wait(predicate, timeout: float = 20.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


class Harness:
    def __init__(self, tmp_path, registry, catalogue, scripts, *, lease_seconds=60.0):
        self.backbone = FakeBackbone().__enter__()
        claims = {"claims": [{"claim": "INV-7 was paid twice", "evidence_id": "ev-42"}]}
        self.services = FakeServices(
            {"librarian.claim.search": lambda b: (200, {"output": claims})}
        ).__enter__()
        self.store = SQLiteTaskStore(tmp_path / "state.db")
        self.store.migrate()
        self.model = PerTaskModel(scripts)
        caps = CapabilitiesConfig.model_validate(
            {
                "services": {"librarian": {"base_url": self.services.url}},
                "broker": {
                    "endpoint": {"base_url": self.services.url},
                    "principal_id": "service:agent-runtime",
                    "agent_id": "agent-runtime",
                },
                "tools": [
                    {
                        "tool": "librarian.claim.search",
                        "service": "librarian",
                        "capability": "librarian.claim.search",
                        "description": "Search knowledge claims.",
                    }
                ],
            }
        )
        runtime = AgentRuntime(
            registry=registry,
            models=FixedModelRouter({MODEL: self.model}),
            tools=[
                catalogue,
                HumanRequestTool(),
                ServiceCapabilityTools(caps, trace_for=correlation_lookup(self.store)),
            ],
            events=StoreEventSink(self.store),
            global_policy=GlobalPolicy(approval_at=SideEffectLevel.MODIFY),
        )
        settings = ServiceSettings(lease_seconds=lease_seconds, max_attempts=3)
        self.settings = settings
        self.runtime = runtime
        intake_cfg = IntakeConfig(directors={PENNY: "penny"}, port=0)
        self.intake = make_server(DeliveryHandler(self.store, intake_cfg), intake_cfg)
        self.url = f"http://127.0.0.1:{self.intake.server_address[1]}/v1/deliveries"
        self.publisher = BackbonePublisher(
            BackboneConfig(endpoint=EndpointConfig(base_url=self.backbone.url)), self.store
        )
        self.server = RuntimeServer(
            [ExecutionService(self.store, runtime, settings=settings, worker_id="w1")],
            intake_server=self.intake,
            publisher=self.publisher,
            poll_seconds=0.05,
            publish_seconds=0.05,
        )

    def start(self):
        self.server.start()
        return self

    def close(self):
        self.server.stop()
        self.server.join(10)
        assert self.server.errors == [], self.server.errors
        self.store.close()
        self.services.__exit__(None, None, None)
        self.backbone.__exit__(None, None, None)

    def deliver(self, event_type: str, payload: dict[str, Any], source: str = PENNY) -> dict:
        body = json.dumps(
            {
                "event_id": str(uuid4()),
                "event_type": event_type,
                "sequence_id": 1,
                "source_service": source,
                "classification": "internal",
                "contains_pii": False,
                "payload": payload,
                "metadata": {},
            }
        ).encode()
        req = urllib.request.Request(
            self.url, data=body, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())

    def submit(self, contract) -> str:
        out = self.deliver(TASK_REQUESTED, {"contract": json.loads(contract.model_dump_json())})
        assert out["outcome"] == "accepted", out
        return str(contract.task_id)

    def published(self, task_id: str, event_type: str) -> list[dict]:
        return [
            e
            for e in self.backbone.of(f"agent-runtime.{event_type}")
            if e["subject"]["id"] == task_id
        ]

    def wait_published(self, task_id: str, event_type: str, count: int = 1) -> dict:
        _wait(
            lambda: len(self.published(task_id, event_type)) >= count,
            what=f"{event_type} for {task_id}",
        )
        return self.published(task_id, event_type)[count - 1]


def _contract(marker: str, **kw: Any):
    kw.setdefault(
        "capability_scope",
        CapabilityScope(allowed_tools=TOOLS, max_side_effect=SideEffectLevel.MODIFY),
    )
    return make_contract(objective=f"[{marker}] Investigate the synthetic payments.", **kw)


@pytest.fixture
def harness(tmp_path, registry, catalogue):
    made: list[Harness] = []

    def make(scripts, **kw):
        h = Harness(tmp_path, registry, catalogue, scripts, **kw).start()
        made.append(h)
        return h

    yield make
    for h in made:
        h.close()


def test_delegation_with_retrieval_and_correction(harness):
    h = harness(
        {
            "deleg": [
                plan("retrieve", "report"),
                call("librarian.claim.search", query="duplicate payments"),
                final(wrong="no summary yet"),  # fails validation: missing deliverable
                final(summary="INV-7 was paid twice [ev-42]."),
            ]
        }
    )
    tid = h.submit(_contract("deleg"))
    done = h.wait_published(tid, "task.completed")
    assert done["payload"]["deliverables"] == {"summary": "INV-7 was paid twice [ev-42]."}
    assert done["payload"]["validation_status"] == "passed"
    # The correction happened inside the runtime, visibly to the director only as a milestone.
    record = h.store.get(UUID(tid))
    assert record.status is TaskStatus.COMPLETED
    assert "correction.requested" in [e.event_type for e in h.store.events(record.task_id)]
    # Retrieval went through the Broker, in the task's trace.
    paths = [c[0] for c in h.services.calls]
    assert paths == ["/v1/authorize", "/v1/capabilities/librarian.claim.search/invoke"]
    assert h.services.calls[1][2]["trace_id"] == str(record.contract.correlation_id)
    assert done["trace_id"] == str(record.contract.correlation_id)
    # Every envelope and trace passed Backbone's validation; the token never leaked.
    assert h.backbone.rejected == []
    assert "cn1.secret-broker-token" not in json.dumps(h.backbone.events)
    # The trace is posted just after the terminal event: wait for it, do not race it.
    _wait(
        lambda: any(t["attributes"]["task_id"] == tid for t in h.backbone.traces),
        what=f"trace for {tid}",
    )


def test_escalation_for_approval_then_completion(harness):
    h = harness(
        {
            "esc": [
                plan(),
                call("write_note", text="flag INV-7 for refund"),
                final(summary="Flagged INV-7."),
            ]
        }
    )
    tid = h.submit(_contract("esc"))
    asked = h.wait_published(tid, "approval.requested")
    assert asked["payload"]["arguments"] == {"text": "flag INV-7 for refund"}
    paused = h.wait_published(tid, "task.paused")
    assert paused["payload"]["pending_approvals"] == ["write_note#0"]
    # A director cannot approve through Backbone by default; a person does, locally.
    from crowsnest_runtime.integration.intake import APPROVAL_DECIDED

    refused = h.deliver(
        APPROVAL_DECIDED,
        {"task_id": tid, "sequence": 0, "approved": True, "decided_by": "user:luke", "note": "ok"},
    )
    assert refused["outcome"] == "rejected"
    rejection = h.wait_published(tid, "request.rejected")
    assert "approvals through Backbone are disabled" in rejection["payload"]["reason"]
    assert h.store.get(UUID(tid)).status is TaskStatus.PAUSED
    h.store.decide_approval(UUID(tid), 0, True, decided_by="luke", note="refund is justified")
    out = h.deliver(CONTROL_REQUESTED, {"task_id": tid, "action": "resume"})
    assert out["outcome"] == "accepted"
    done = h.wait_published(tid, "task.completed")
    assert done["payload"]["deliverables"] == {"summary": "Flagged INV-7."}


def test_question_to_a_person_relayed_by_the_director(harness):
    def uses_answer(request):
        data = [m.content for m in request.messages if not m.trusted]
        assert any('"answer": "Use Q3 only"' in d for d in data)
        return final(summary="Q3 reconciled.")

    h = harness(
        {
            "ask": [
                plan(),
                call(HUMAN_REQUEST_TOOL, question="Which quarter should I reconcile?"),
                uses_answer,
            ]
        }
    )
    tid = h.submit(_contract("ask"))
    asked = h.wait_published(tid, "human-input.requested")
    assert asked["payload"]["question"] == {"question": "Which quarter should I reconcile?"}
    out = h.deliver(
        INPUT_PROVIDED,
        {"task_id": tid, "sequence": 0, "answer": "Use Q3 only", "answered_by": "user:luke"},
    )
    assert out["outcome"] == "accepted", out
    done = h.wait_published(tid, "task.completed")
    assert done["payload"]["deliverables"] == {"summary": "Q3 reconciled."}


def test_cancellation_by_the_director(harness):
    gate = threading.Event()

    def slow(request):
        gate.wait(10)
        return call("search", query="more")

    h = harness({"cancel": [plan(), call("search", query="first"), slow, final(summary="x")]})
    tid = h.submit(_contract("cancel"))
    h.wait_published(tid, "task.started")
    out = h.deliver(CONTROL_REQUESTED, {"task_id": tid, "action": "cancel_immediately"})
    assert out["outcome"] == "accepted"
    gate.set()
    cancelled = h.wait_published(tid, "task.cancelled")
    assert cancelled["payload"]["reason"] == "cancelled"
    assert cancelled["payload"]["completed_effects"] == ["search#0"]


def test_recovery_after_a_worker_dies(harness, tmp_path):
    """A worker that claimed the task vanished; the service takes over after its lease lapses."""
    h = harness({"recover": [plan(), final(summary="recovered")]}, lease_seconds=3)
    h.server.stop()  # pause the service while we stage a dead worker
    h.server.join(10)
    c = _contract("recover")
    h.store.enqueue(c, "standard")
    from crowsnest_runtime.state.store import Capacity

    dead = h.store.claim("dead-worker", 3, Capacity())
    assert dead is not None and dead.task.task_id == c.task_id
    # Restart serving with a fresh worker (same database).
    revived = RuntimeServer(
        [ExecutionService(h.store, h.runtime, settings=h.settings, worker_id="w2")],
        publisher=h.publisher,
        poll_seconds=0.1,
        publish_seconds=0.05,
    )
    revived.start()
    try:
        done = h.wait_published(str(c.task_id), "task.completed")
        assert done["payload"]["deliverables"] == {"summary": "recovered"}
        assert h.store.get(c.task_id).attempts == 2
    finally:
        revived.stop()
        revived.join(10)


def test_events_are_published_once_each(harness):
    h = harness({"once": [plan(), final(summary="ok")]})
    tid = h.submit(_contract("once", deliverables=(Deliverable(name="summary"),)))
    h.wait_published(tid, "task.completed")
    h.publisher.flush()
    ids = [e["event_id"] for e in h.backbone.events]
    assert len(ids) == len(set(ids))
