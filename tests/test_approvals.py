"""Phase 4 exit gate: no high-risk effect before a person approves the exact call."""

from __future__ import annotations

from typing import Any

import pytest
from conftest import MODEL, FixedClock, call, final, make_contract, plan
from test_durable_execution import SCOPE, Crash, CrashingStore, ExternalService, _StoreSink
from test_store_conformance import ManualClock

from crowsnest_runtime import AgentRuntime, RiskPolicy
from crowsnest_runtime.adapters.models import FixedModelRouter, ScriptedModel
from crowsnest_runtime.core.contracts import ActionOutcome, SideEffectLevel, TaskStatus
from crowsnest_runtime.policy.gate import GlobalPolicy, RiskClass
from crowsnest_runtime.service import ExecutionService, ServiceSettings
from crowsnest_runtime.state import Capacity, InvalidTransition

# Approval at MODIFY without mandatory review, so these tests isolate approvals.
CLASSES = (("low", RiskClass()), ("gated", RiskClass(approval_at=SideEffectLevel.MODIFY)))
HIGH = RiskPolicy(risk_class="gated")


def policy(**kw: Any) -> GlobalPolicy:
    return GlobalPolicy(risk_classes=CLASSES, **kw)


@pytest.fixture
def env(tmp_path, registry):
    clock = ManualClock()
    store = CrashingStore(tmp_path / "state.db", clock=clock)
    store.migrate()
    external = ExternalService()

    def worker(model, name="w", policy: GlobalPolicy | None = None) -> ExecutionService:  # noqa: F811
        runtime = AgentRuntime(
            registry=registry,
            models=FixedModelRouter({MODEL: model}),
            tools=[external],
            events=_StoreSink(store),
            clock=FixedClock(),
            global_policy=policy or globals()["policy"](),
        )
        return ExecutionService(
            store,
            runtime,
            settings=ServiceSettings(lease_seconds=60, capacity=Capacity(4, 1)),
            worker_id=name,
        )

    worker.store, worker.external, worker.clock = store, external, clock  # type: ignore[attr-defined]
    return worker


def submit(env, model, **kw: Any):
    kw.setdefault("capability_scope", SCOPE)
    kw.setdefault("risk_policy", HIGH)
    c = make_contract(**kw)
    svc = env(model)
    svc.submit(c)
    return c, svc


def test_high_risk_call_waits_for_approval_then_runs_exactly_as_approved(env):
    model = ScriptedModel(
        [plan(), call("search"), call("write_note", text="approved text"), final(summary="s")]
    )
    c, svc = submit(env, model)
    rec = svc.run_next()
    assert rec.status is TaskStatus.PAUSED and rec.status_reason == "awaiting_approval"
    assert rec.result.failure_report.pending_approvals == ("write_note#1",)
    assert env.external.effects("write_note") == 0  # READ ran, MODIFY did not
    assert len(env.external.calls) == 1
    asked = len(model.requests)

    [(task_id, pending)] = env.store.pending_approvals()
    assert task_id == c.task_id and pending.arguments == {"text": "approved text"}
    with pytest.raises(InvalidTransition, match="approve or deny"):
        svc.resume(c.task_id)

    svc.approve(c.task_id, 1, by="lukas", note="text checked")
    svc.resume(c.task_id)
    rec = svc.run_next()
    assert rec.status is TaskStatus.COMPLETED
    assert env.external.applied[f"{c.task_id}:1"] == {"tool": "write_note", "text": "approved text"}
    # The approved call ran from the record; the model was not consulted before it ran.
    assert len(model.requests) == asked + 1
    types = [e.event_type for e in env.store.events(c.task_id)]
    assert types.index("approval.requested") < types.index("approval.granted")
    last_success = len(types) - 1 - types[::-1].index("action.succeeded")
    assert types.index("approval.granted") < last_success
    [stored] = [a for a in env.store.actions(c.task_id) if a.record.sequence == 1]
    assert stored.record.outcome is ActionOutcome.SUCCEEDED


def test_denied_call_never_runs_and_the_agent_is_told(env):
    model = ScriptedModel([plan(), call("write_note", text="x"), final(summary="without it")])
    c, svc = submit(env, model)
    svc.run_next()
    svc.deny(c.task_id, 0, by="lukas", note="not needed")
    svc.resume(c.task_id)
    rec = svc.run_next()
    assert rec.status is TaskStatus.COMPLETED
    assert env.external.calls == []
    [stored] = env.store.actions(c.task_id)
    assert stored.record.outcome is ActionOutcome.DENIED
    assert "denied by lukas: not needed" in stored.record.detail
    last = model.requests[-1].messages
    assert any("denied by lukas" in m.content for m in last)


def test_policy_narrowed_after_request_overrides_approval(env):
    model = ScriptedModel([plan(), call("write_note", text="x"), final(summary="s")])
    c, svc = submit(env, model)
    svc.run_next()
    svc.approve(c.task_id, 0, by="lukas", note="ok")
    svc.resume(c.task_id)
    stricter = env(model, policy=policy(denied_tools=frozenset({"write_note"})))
    rec = stricter.run_next()
    assert rec.status is TaskStatus.COMPLETED
    assert env.external.calls == []
    assert env.store.actions(c.task_id)[0].record.outcome is ActionOutcome.DENIED


def test_crash_after_approved_intent_recovers_without_duplicate(env):
    model = ScriptedModel([plan(), call("write_note", text="x"), final(summary="s")])
    c, svc = submit(env, model)
    svc.run_next()
    svc.approve(c.task_id, 0, by="lukas", note="ok")
    svc.resume(c.task_id)
    env.external.crash = "after_effect"
    with pytest.raises(Crash):
        env(model, "w1").run_next()
    env.clock.advance(61)
    rec = env(model, "w2").run_next()
    assert rec.status is TaskStatus.COMPLETED
    assert env.external.effects("write_note") == 1


def test_crash_while_awaiting_approval_keeps_waiting(env):
    model = ScriptedModel([plan(), call("write_note", text="x"), final(summary="s")])
    c, svc = submit(env, model)
    env.store.crash_after = None
    original = env.store.finish

    def die(lease, result):
        raise Crash

    env.store.finish = die
    with pytest.raises(Crash):
        svc.run_next()  # the pause result was never stored
    env.store.finish = original
    env.clock.advance(61)
    rec = env(model, "w2").run_next()
    assert rec.status is TaskStatus.PAUSED and rec.status_reason == "awaiting_approval"
    assert env.external.calls == []


@pytest.mark.parametrize("who", ["agent:researcher@v1", "instance:123", "worker:w1", " "])
def test_only_people_decide_approvals(env, who):
    model = ScriptedModel([plan(), call("write_note", text="x")])
    c, svc = submit(env, model)
    svc.run_next()
    with pytest.raises(InvalidTransition, match="person"):
        svc.approve(c.task_id, 0, by=who, note="self-approved")


def test_approval_needs_a_note_a_pause_and_a_pending_action(env):
    model = ScriptedModel([plan(), call("search"), call("write_note", text="x")])
    c, svc = submit(env, model)
    with pytest.raises(InvalidTransition, match="paused"):
        svc.approve(c.task_id, 0, by="lukas", note="early")
    svc.run_next()
    with pytest.raises(InvalidTransition, match="note"):
        svc.approve(c.task_id, 1, by="lukas", note=" ")
    with pytest.raises(InvalidTransition, match="not awaiting approval"):
        svc.approve(c.task_id, 0, by="lukas", note="the READ call")
    svc.approve(c.task_id, 1, by="lukas", note="ok")
    with pytest.raises(InvalidTransition, match="not awaiting approval"):
        svc.deny(c.task_id, 1, by="lukas", note="changed my mind")


def test_cancel_while_awaiting_approval(env):
    model = ScriptedModel([plan(), call("write_note", text="x")])
    c, svc = submit(env, model)
    svc.run_next()
    assert svc.cancel(c.task_id).status is TaskStatus.CANCELLED
    with pytest.raises(InvalidTransition):
        svc.approve(c.task_id, 0, by="lukas", note="too late")
    assert env.external.calls == []


def test_thresholds_by_risk_class_and_global_policy(env):
    # Low risk: MODIFY runs without approval; the default global threshold is EXECUTE.
    model = ScriptedModel([plan(), call("write_note", text="x"), final(summary="s")])
    c, svc = submit(env, model, risk_policy=RiskPolicy(risk_class="low"))
    assert svc.run_next().status is TaskStatus.COMPLETED

    # An operator can lower the global threshold for every task.
    model = ScriptedModel([plan(), call("write_note", text="y")])
    c2 = make_contract(capability_scope=SCOPE)
    env(model).submit(c2)
    lowered = env(model, policy=policy(approval_at=SideEffectLevel.PREPARE))
    rec = lowered.run_next()
    assert rec.task_id == c2.task_id and rec.status_reason == "awaiting_approval"
