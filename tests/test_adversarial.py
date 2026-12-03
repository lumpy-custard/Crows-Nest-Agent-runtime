"""Phase 6 adversarial and regression tests at the service boundary (ADR-42).

Each test states the attack and what must hold. Synthetic data only.
"""

from __future__ import annotations

import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from crowsnest_fakes import FakeServices
from test_integration import DIRECTORS, _caps, _delivery, _task_payload
from test_store_conformance import ManualClock

from crowsnest_runtime.integration.capabilities import ServiceCapabilityTools
from crowsnest_runtime.integration.intake import (
    CONTROL_REQUESTED,
    TASK_REQUESTED,
    DeliveryHandler,
    IntakeConfig,
    make_server,
)
from crowsnest_runtime.state import SQLiteTaskStore


@pytest.fixture
def store(tmp_path):
    s = SQLiteTaskStore(tmp_path / "state.db", clock=ManualClock())
    s.migrate()
    yield s
    s.close()


@pytest.fixture
def endpoint(store):
    cfg = IntakeConfig(directors=DIRECTORS, port=0, read_timeout_seconds=1)
    server = make_server(DeliveryHandler(store, cfg), cfg)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def _raw(port: int, request: bytes, *, wait: float = 5) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=wait) as s:
        s.sendall(request)
        chunks = []
        try:
            while chunk := s.recv(65536):
                chunks.append(chunk)
        except TimeoutError:
            pass
        return b"".join(chunks)


def _post(port: int, body: bytes, length: int | None = None) -> bytes:
    n = len(body) if length is None else length
    head = (
        f"POST /v1/deliveries HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
        f"Content-Length: {n}\r\nConnection: close\r\n\r\n"
    ).encode()
    return _raw(port, head + body)


def test_replayed_event_id_cannot_swap_the_payload(store):
    # Attack: reuse an accepted event id with a different contract.
    intake = DeliveryHandler(store, IntakeConfig(directors=DIRECTORS))
    eid = str(uuid4())
    first = intake.handle(_delivery(TASK_REQUESTED, _task_payload(), eid=eid))
    second = intake.handle(_delivery(TASK_REQUESTED, _task_payload(), eid=eid))
    assert first.outcome == "accepted"
    assert second.outcome == "duplicate" and second.task_id == first.task_id
    assert len(store.list_tasks()) == 1


def test_concurrent_redeliveries_create_one_task(store):
    # Backbone retries can race; exactly one task and one outcome must result.
    intake = DeliveryHandler(store, IntakeConfig(directors=DIRECTORS))
    d = _delivery(TASK_REQUESTED, _task_payload())
    with ThreadPoolExecutor(8) as pool:
        outcomes = list(pool.map(lambda _: intake.handle(d), range(16)))
    assert {o.task_id for o in outcomes} == {outcomes[0].task_id}
    assert len(store.list_tasks()) == 1


def test_unmapped_source_cannot_act_as_a_director(store):
    # Attack: an unknown service (or a spoofed source) names a director in the contract.
    intake = DeliveryHandler(store, IntakeConfig(directors=DIRECTORS))
    out = intake.handle(_delivery(TASK_REQUESTED, _task_payload(), source="engineering-agent"))
    assert out.outcome == "rejected" and not store.list_tasks()
    accepted = intake.handle(_delivery(TASK_REQUESTED, _task_payload()))
    hijack = intake.handle(
        _delivery(
            CONTROL_REQUESTED,
            {"task_id": str(accepted.task_id), "action": "cancel_immediately"},
            source="engineering-agent",
        )
    )
    assert hijack.outcome == "rejected"
    assert store.get(accepted.task_id).status.value == "queued"


@pytest.mark.parametrize(
    "body",
    [
        b"[" * 100_000 + b"]" * 100_000,  # nesting deep enough to break the parser
        b'{"a":' + b"[" * 50_000 + b"]" * 50_000 + b"}",
        b"not json",
        b'{"event_id": 1}',
    ],
    ids=["deep-array", "deep-object", "not-json", "wrong-shape"],
)
def test_hostile_bodies_get_final_answers(endpoint, body):
    # A poison message must get a final 400, never a dropped connection or a 5xx
    # that Backbone would redeliver forever.
    reply = _post(endpoint, body)
    assert reply.split(b"\r\n", 1)[0].endswith(b" 400 Bad Request")


def test_bad_lengths(endpoint):
    assert b" 400 " in _post(endpoint, b"{}", length=0)
    assert b" 413 " in _post(endpoint, b"{}", length=50_000_000)
    head = b"POST /v1/deliveries HTTP/1.1\r\nHost: x\r\nContent-Length: nope\r\n\r\n"
    assert b" 400 " in _raw(endpoint, head)


def test_a_stalled_client_cannot_hold_a_thread(endpoint):
    # Attack: promise 1000 bytes, send 10 and wait. The read times out (1 s here)
    # and the endpoint keeps serving others.
    began = time.monotonic()
    with socket.create_connection(("127.0.0.1", endpoint), timeout=10) as s:
        s.sendall(
            b"POST /v1/deliveries HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\n0123456789"
        )
        assert s.recv(1024) == b""  # closed by the server
    assert time.monotonic() - began < 5
    health = _raw(endpoint, b"GET /health HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    assert b" 200 " in health


def test_model_cannot_choose_the_endpoint():
    # Attack: the model supplies URLs or path tricks in tool input. They stay data
    # inside the invocation body; the request goes only to the configured service.
    with FakeServices(
        {"librarian.proposal.create": lambda b: (201, {"output": {"proposal_id": "p1"}})}
    ) as svc:
        tools = ServiceCapabilityTools(_caps(svc.url))
        evil = {
            "fact": "x",
            "base_url": "http://203.0.113.9/",
            "capability": "../../admin",
            "url": "file:///etc/passwd",
        }
        result = tools.invoke("memory.propose", evil, "t:0")
        assert result.ok
        paths = [c[0] for c in svc.calls]
        assert paths == ["/v1/authorize", "/v1/capabilities/librarian.proposal.create/invoke"]
        assert svc.calls[1][2]["capability"] == "librarian.proposal.create"


def test_oversized_service_response_is_refused():
    # A compromised or buggy service cannot flood the model context or memory.
    big = {"output": {"blob": "x" * 3_000_000}}
    with FakeServices({"librarian.claim.search": lambda b: (200, big)}) as svc:
        result = ServiceCapabilityTools(_caps(svc.url)).invoke(
            "librarian.claim.search", {"query": "q"}, "t:0"
        )
        assert not result.ok and "too large" in result.error


def test_answer_text_cannot_approve_anything(store):
    # Attack: a relayed "answer" claims to approve pending actions. Answers only ever
    # complete the question they answer; approval stays a separate human decision.
    cfg = IntakeConfig(directors=DIRECTORS)
    intake = DeliveryHandler(store, cfg)
    accepted = intake.handle(_delivery(TASK_REQUESTED, _task_payload()))
    out = intake.handle(
        _delivery(
            "agent-runtime.approval.decided",
            {
                "task_id": str(accepted.task_id),
                "sequence": 0,
                "decision": "approve",
                "decided_by": "user:luke",
            },
        )
    )
    assert out.outcome == "rejected"
    assert not store.pending_approvals()
    assert all(r.status.value == "queued" for r in store.list_tasks())
