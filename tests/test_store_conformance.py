"""Conformance suite for every TaskStore implementation (ADR-38).

A PostgreSQL store must pass this same suite: add its factory to STORES.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from conftest import make_contract

from crowsnest_runtime.core.contracts import (
    ActionOutcome,
    ActionRecord,
    Checkpoint,
    Event,
    FailureReport,
    Priority,
    ResourceUsage,
    Result,
    SideEffectLevel,
    TaskStatus,
)
from crowsnest_runtime.core.journal import Control, LeaseLost, StoredAction
from crowsnest_runtime.state import (
    BudgetExtension,
    Capacity,
    DuplicateTask,
    InvalidTransition,
    SQLiteTaskStore,
    TaskNotFound,
    TaskStore,
)


class ManualClock:
    def __init__(self) -> None:
        self.t = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
        self._lock = threading.Lock()

    def now(self) -> datetime:
        with self._lock:
            return self.t

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.t += timedelta(seconds=seconds)


def _sqlite(path, clock):
    return SQLiteTaskStore(path / "state.db", clock=clock)


STORES = {"sqlite": _sqlite}
WIDE = Capacity(max_concurrent=10, reserved_for_directors=0)


@pytest.fixture
def clock():
    return ManualClock()


@pytest.fixture(params=sorted(STORES))
def factory(request, tmp_path, clock):
    made = []

    def make():
        store = STORES[request.param](tmp_path, clock)
        store.migrate()
        made.append(store)
        return store

    yield make
    for s in made:
        s.close()


@pytest.fixture
def store(factory) -> TaskStore:
    return factory()


def _intent(seq: int, outcome=ActionOutcome.INTENDED) -> ActionRecord:
    return ActionRecord(
        action_id=uuid4(),
        sequence=seq,
        tool="write_note",
        side_effect=SideEffectLevel.MODIFY,
        idempotency_key=f"k:{seq}",
        outcome=outcome,
    )


def _checkpoint(task_id, seq: int) -> Checkpoint:
    return Checkpoint(
        task_id=task_id,
        sequence=seq,
        state=TaskStatus.RUNNING,
        action_ledger_position=seq,
        configuration_version="researcher@v1",
    )


def _result(task_id, status=TaskStatus.PAUSED, reason="step_limit") -> Result:
    return Result(
        task_id=task_id,
        attempt_id=uuid4(),
        status=status,
        resource_usage=ResourceUsage(),
        failure_report=FailureReport(reason=reason, detail="d", resumable=True),
    )


def test_satisfies_protocol_and_migrations_are_idempotent(store):
    assert isinstance(store, TaskStore)
    store.migrate()
    store.migrate()


def test_enqueue_get_and_list(store):
    c = make_contract()
    rec = store.enqueue(c, "standard")
    assert rec.status is TaskStatus.QUEUED and rec.contract == c and rec.attempts == 0
    assert store.get(c.task_id) == rec
    assert [r.task_id for r in store.list_tasks(TaskStatus.QUEUED)] == [c.task_id]
    assert store.list_tasks(TaskStatus.RUNNING) == []
    with pytest.raises(DuplicateTask):
        store.enqueue(c, "standard")
    with pytest.raises(TaskNotFound):
        store.get(uuid4())


def test_claim_orders_by_priority_then_age(store):
    low = store.enqueue(make_contract(priority=Priority.LOW), "standard")
    first = store.enqueue(make_contract(), "standard")
    second = store.enqueue(make_contract(), "standard")
    urgent = store.enqueue(make_contract(priority=Priority.URGENT), "standard")
    order = [store.claim("w", 60, WIDE).task_id for _ in range(4)]
    assert order == [urgent.task_id, first.task_id, second.task_id, low.task_id]
    assert store.claim("w", 60, WIDE) is None


def test_reprioritise_changes_claim_order(store):
    a = store.enqueue(make_contract(), "standard")
    b = store.enqueue(make_contract(priority=Priority.LOW), "standard")
    store.set_priority(b.task_id, Priority.HIGH)
    assert store.claim("w", 60, WIDE).task_id == b.task_id
    assert store.get(a.task_id).status is TaskStatus.QUEUED


def test_director_capacity_is_reserved(store):
    cap = Capacity(max_concurrent=2, reserved_for_directors=1)
    s1 = store.enqueue(make_contract(priority=Priority.URGENT), "standard")
    s2 = store.enqueue(make_contract(priority=Priority.URGENT), "standard")
    d = store.enqueue(make_contract(priority=Priority.LOW), "director")
    assert store.claim("w1", 60, cap).task_id == s1.task_id
    # The only free slot is reserved, so urgent standard work waits for the director.
    assert store.claim("w2", 60, cap).task_id == d.task_id
    assert store.claim("w3", 60, cap) is None
    assert store.get(s2.task_id).status is TaskStatus.QUEUED


def test_directors_can_use_standard_slots(store):
    cap = Capacity(max_concurrent=2, reserved_for_directors=1)
    d1 = store.enqueue(make_contract(), "director")
    d2 = store.enqueue(make_contract(), "director")
    assert {store.claim("w", 60, cap).task_id for _ in range(2)} == {d1.task_id, d2.task_id}


def test_claim_sets_lease_and_attempts(store, clock):
    c = make_contract()
    store.enqueue(c, "standard")
    lease = store.claim("w1", 30, WIDE)
    rec = store.get(c.task_id)
    assert rec.status is TaskStatus.RUNNING and rec.lease_owner == "w1" and rec.attempts == 1
    assert lease.expires_at == clock.now() + timedelta(seconds=30)
    clock.advance(20)
    renewed = store.renew(lease, 30)
    assert renewed.expires_at == clock.now() + timedelta(seconds=30)
    assert store.requeue_expired(3) == []


def test_expired_lease_is_fenced(store, clock):
    c = make_contract()
    store.enqueue(c, "standard")
    old = store.claim("w1", 30, WIDE)
    store.record_action(old, StoredAction(_intent(0), {"a": 1}))
    clock.advance(31)
    assert store.requeue_expired(3) == [c.task_id]
    assert store.get(c.task_id).status_reason == "lease_expired"
    new = store.claim("w2", 30, WIDE)
    assert new.token > old.token
    for write in (
        lambda: store.record_action(old, StoredAction(_intent(1))),
        lambda: store.save_checkpoint(old, _checkpoint(c.task_id, 0)),
        lambda: store.renew(old, 30),
        lambda: store.finish(old, _result(c.task_id)),
    ):
        with pytest.raises(LeaseLost):
            write()
    store.record_action(new, StoredAction(_intent(1)))
    assert [a.record.sequence for a in store.actions(c.task_id)] == [0, 1]
    assert store.get(c.task_id).attempts == 2


def test_repeated_expiry_pauses_instead_of_looping(store, clock):
    c = make_contract()
    store.enqueue(c, "standard")
    for _ in range(2):
        store.claim("w", 10, WIDE)
        clock.advance(11)
        store.requeue_expired(2)
    rec = store.get(c.task_id)
    assert rec.status is TaskStatus.PAUSED and rec.status_reason == "lease_expired_repeatedly"


def test_actions_upsert_and_round_trip(store):
    c = make_contract()
    store.enqueue(c, "standard")
    lease = store.claim("w", 60, WIDE)
    intent = _intent(0)
    store.record_action(lease, StoredAction(intent, {"text": "x"}))
    done = intent.model_copy(update={"outcome": ActionOutcome.SUCCEEDED})
    store.record_action(lease, StoredAction(done, {"text": "x"}, {"rows": [1, 2]}))
    [stored] = store.actions(c.task_id)
    assert stored.record == done and stored.arguments == {"text": "x"}
    assert stored.output == {"rows": [1, 2]}


def test_checkpoints_latest_wins(store):
    c = make_contract()
    store.enqueue(c, "standard")
    lease = store.claim("w", 60, WIDE)
    assert store.latest_checkpoint(c.task_id) is None
    for seq in range(3):
        store.save_checkpoint(lease, _checkpoint(c.task_id, seq))
    assert store.latest_checkpoint(c.task_id).sequence == 2


def test_finish_and_terminal_states(store):
    c = make_contract()
    store.enqueue(c, "standard")
    lease = store.claim("w", 60, WIDE)
    store.request_control(c.task_id, Control.PAUSE)
    rec = store.finish(lease, _result(c.task_id, reason="director_pause"))
    assert rec.status is TaskStatus.PAUSED and rec.status_reason == "director_pause"
    assert rec.control is Control.NONE and rec.lease_owner is None
    assert rec.result is not None and rec.result.status is TaskStatus.PAUSED
    with pytest.raises(InvalidTransition):
        store.finish(lease, _result(c.task_id, status=TaskStatus.RUNNING))


def test_controls_by_state(store):
    queued = store.enqueue(make_contract(), "standard")
    assert store.request_control(queued.task_id, Control.CANCEL).status is TaskStatus.CANCELLED
    with pytest.raises(InvalidTransition):
        store.request_control(queued.task_id, Control.PAUSE)

    held = store.enqueue(make_contract(), "standard")
    assert store.request_control(held.task_id, Control.PAUSE).status is TaskStatus.PAUSED

    running = store.enqueue(make_contract(), "standard")
    store.claim("w", 60, WIDE)
    rec = store.request_control(running.task_id, Control.CANCEL_IMMEDIATE)
    assert rec.status is TaskStatus.RUNNING
    assert store.control(running.task_id) is Control.CANCEL_IMMEDIATE


def test_resume_applies_budget_extension(store):
    c = make_contract()
    store.enqueue(c, "standard")
    lease = store.claim("w", 60, WIDE)
    store.finish(lease, _result(c.task_id))
    with pytest.raises(ValueError):
        BudgetExtension(steps=-1)
    rec = store.resume(c.task_id, BudgetExtension(steps=5, tool_calls=2))
    assert rec.status is TaskStatus.QUEUED and rec.attempts == 0
    eff = rec.effective_contract()
    assert eff.limits.max_steps == c.limits.max_steps + 5
    assert eff.limits.max_tool_calls == c.limits.max_tool_calls + 2
    with pytest.raises(InvalidTransition):
        store.resume(c.task_id, BudgetExtension())


def test_uncertain_actions_must_be_resolved_before_resume(store):
    c = make_contract()
    store.enqueue(c, "standard")
    lease = store.claim("w", 60, WIDE)
    store.record_action(lease, StoredAction(_intent(0, ActionOutcome.UNKNOWN), {"amount": 5}))
    with pytest.raises(InvalidTransition):
        store.resolve_action(c.task_id, 0, "succeeded", resolved_by="ops", note="early")
    store.finish(lease, _result(c.task_id, reason="uncertain_side_effect"))
    with pytest.raises(InvalidTransition):
        store.resume(c.task_id, BudgetExtension())
    with pytest.raises(InvalidTransition):
        store.resolve_action(c.task_id, 0, "succeeded", resolved_by=" ", note="x")
    resolved = store.resolve_action(
        c.task_id, 0, "succeeded", resolved_by="ops", note="bank confirms payment"
    )
    assert resolved.record.outcome is ActionOutcome.SUCCEEDED
    assert "bank confirms" in resolved.record.detail
    with pytest.raises(InvalidTransition):
        store.resolve_action(c.task_id, 0, "failed", resolved_by="ops", note="again")
    assert store.resume(c.task_id, BudgetExtension()).status is TaskStatus.QUEUED


def test_events_are_kept_in_order(store, clock):
    c = make_contract()
    store.enqueue(c, "standard")
    for i, kind in enumerate(("task.received", "plan.created", "task.completed")):
        store.append_event(
            Event(
                sequence=i,
                event_type=kind,
                task_id=c.task_id,
                correlation_id=c.correlation_id,
                actor_id="instance:x",
                timestamp=clock.now(),
                payload={"i": i},
            )
        )
    assert [e.event_type for e in store.events(c.task_id)] == [
        "task.received",
        "plan.created",
        "task.completed",
    ]


def test_concurrent_claims_never_double_assign(factory):
    seed = factory()
    ids = {seed.enqueue(make_contract(), "standard").task_id for _ in range(30)}
    claimed: list = []
    lock = threading.Lock()

    def worker(n: int) -> None:
        own = factory()
        while (lease := own.claim(f"w{n}", 60, Capacity(max_concurrent=100))) is not None:
            with lock:
                claimed.append(lease.task_id)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(claimed) == sorted(ids)


def test_approval_decisions(store):
    c = make_contract()
    store.enqueue(c, "standard")
    lease = store.claim("w", 60, WIDE)
    waiting = _intent(0, ActionOutcome.AWAITING_APPROVAL)
    store.record_action(lease, StoredAction(waiting, {"amount": 5}))
    store.record_action(lease, StoredAction(_intent(1, ActionOutcome.AWAITING_APPROVAL), {}))
    with pytest.raises(InvalidTransition, match="paused"):
        store.decide_approval(c.task_id, 0, True, decided_by="ops", note="early")
    store.finish(lease, _result(c.task_id, reason="awaiting_approval"))
    assert [(t, a.record.sequence) for t, a in store.pending_approvals()] == [
        (c.task_id, 0),
        (c.task_id, 1),
    ]
    with pytest.raises(InvalidTransition, match="person"):
        store.decide_approval(c.task_id, 0, True, decided_by="agent:x", note="n")
    with pytest.raises(InvalidTransition, match="note"):
        store.decide_approval(c.task_id, 0, True, decided_by="ops", note="")
    approved = store.decide_approval(c.task_id, 0, True, decided_by="ops", note="fine")
    assert approved.record.outcome is ActionOutcome.APPROVED
    assert approved.arguments == {"amount": 5}  # the decision never changes the call
    with pytest.raises(InvalidTransition, match="approve or deny"):
        store.resume(c.task_id, BudgetExtension())
    denied = store.decide_approval(c.task_id, 1, False, decided_by="ops", note="no")
    assert denied.record.outcome is ActionOutcome.DENIED and "denied by ops: no" in (
        denied.record.detail
    )
    assert store.pending_approvals() == []
    with pytest.raises(InvalidTransition, match="not awaiting"):
        store.decide_approval(c.task_id, 1, True, decided_by="ops", note="changed mind")
    assert store.resume(c.task_id, BudgetExtension()).status is TaskStatus.QUEUED


def test_arguments_are_immutable_once_recorded(store):
    c = make_contract()
    store.enqueue(c, "standard")
    lease = store.claim("w", 60, WIDE)
    store.record_action(lease, StoredAction(_intent(0, ActionOutcome.AWAITING_APPROVAL), {"a": 1}))
    store.record_action(lease, StoredAction(_intent(0, ActionOutcome.INTENDED), {"a": 999}))
    assert store.actions(c.task_id)[0].arguments == {"a": 1}
