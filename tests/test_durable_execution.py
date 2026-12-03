"""Phase 3 exit gate: crash recovery at tool boundaries, no duplicate effects,
uncertain outcomes escalate, priority contention, controls and budgets."""

from __future__ import annotations

from typing import Any

import pytest
from conftest import MODEL, FixedClock, call, final, make_contract, plan
from test_store_conformance import ManualClock

from crowsnest_runtime import AgentRuntime, CapabilityScope, SideEffectLevel, ToolSpec
from crowsnest_runtime.adapters.models import FixedModelRouter, ScriptedModel
from crowsnest_runtime.core.contracts import ActionOutcome, Limits, Priority, TaskStatus
from crowsnest_runtime.core.journal import Control, StoredAction
from crowsnest_runtime.core.ports import ToolResult
from crowsnest_runtime.service import ExecutionService, ServiceSettings
from crowsnest_runtime.state import BudgetExtension, Capacity, InvalidTransition, SQLiteTaskStore


class Crash(BaseException):
    """Simulates the worker process dying. Nothing in the runtime catches it."""


class ExternalService:
    """A synthetic external system that records each effect it applies.

    Idempotent tools deduplicate by idempotency key, as a real idempotent API
    would. ``crash`` injects a process death before or after the effect.
    """

    def __init__(self, *, reconcilable: bool = False) -> None:
        self.applied: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []
        self.crash: str | None = None  # "before_effect" | "after_effect"
        self.hooks: dict[str, Any] = {}
        if reconcilable:
            self.reconcile = self._reconcile

    def list_tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(name="write_note", side_effect=SideEffectLevel.MODIFY, idempotent=True),
            ToolSpec(name="send_payment", side_effect=SideEffectLevel.MODIFY, idempotent=False),
            ToolSpec(name="update_record", side_effect=SideEffectLevel.MODIFY),
            ToolSpec(name="search", side_effect=SideEffectLevel.READ),
        ]

    def invoke(self, name: str, arguments: dict[str, Any], key: str) -> ToolResult:
        self.calls.append(key)
        if hook := self.hooks.pop(name, None):
            out = hook()
            if isinstance(out, ToolResult):
                return out
        if self.crash == "before_effect":
            self.crash = None
            raise Crash
        if name == "search":
            return ToolResult(ok=True, output=["doc-1"])
        if key in self.applied and name != "send_payment":
            return ToolResult(ok=True, output={"applied": key, "deduplicated": True})
        self.applied.setdefault(key, {"tool": name, **arguments})
        if name == "send_payment":
            self.applied[f"{key}#{len(self.calls)}"] = {"tool": name, **arguments}
        if self.crash == "after_effect":
            self.crash = None
            raise Crash
        return ToolResult(ok=True, output={"applied": key})

    def _reconcile(self, tool: str, key: str) -> ToolResult | None:
        if key in self.applied:
            return ToolResult(ok=True, output={"applied": key, "reconciled": True})
        return None

    def effects(self, tool: str) -> int:
        return sum(1 for k, v in self.applied.items() if v["tool"] == tool and "#" not in k)

    def payments(self) -> int:
        return sum(1 for k in self.applied if "#" in k)


class CrashingStore(SQLiteTaskStore):
    """Dies right after a chosen durable write (outcome recorded / checkpoint saved)."""

    crash_after: str | None = None  # "outcome" | "checkpoint:<n>"

    def record_action(self, lease, action: StoredAction) -> None:
        super().record_action(lease, action)
        if self.crash_after == "outcome" and action.record.outcome is ActionOutcome.SUCCEEDED:
            self.crash_after = None
            raise Crash

    def save_checkpoint(self, lease, checkpoint) -> None:
        if self.crash_after == f"checkpoint:{checkpoint.sequence}":
            self.crash_after = None
            raise Crash
        super().save_checkpoint(lease, checkpoint)


SCOPE = CapabilityScope(
    allowed_tools=frozenset({"write_note", "send_payment", "update_record", "search"}),
    max_side_effect=SideEffectLevel.MODIFY,
)


@pytest.fixture
def clock():
    return ManualClock()


@pytest.fixture
def env(tmp_path, registry, clock):
    """Factory for a fresh worker (new runtime + store connection) over one database."""
    store = CrashingStore(tmp_path / "state.db", clock=clock)
    store.migrate()
    external = ExternalService()
    settings = ServiceSettings(lease_seconds=60, max_attempts=3, capacity=Capacity(4, 1))

    def worker(model: ScriptedModel, name: str = "w", **kw: Any) -> ExecutionService:
        runtime = AgentRuntime(
            registry=registry,
            models=FixedModelRouter({MODEL: model}),
            tools=[kw.pop("tools", external)],
            events=_StoreSink(store),
            clock=FixedClock(),
        )
        return ExecutionService(store, runtime, settings=settings, worker_id=name)

    worker.store = store  # type: ignore[attr-defined]
    worker.external = external  # type: ignore[attr-defined]
    return worker


class _StoreSink:
    def __init__(self, store) -> None:
        self.store = store

    def emit(self, event) -> None:
        self.store.append_event(event)


def contract(**kw: Any):
    kw.setdefault("capability_scope", SCOPE)
    return make_contract(**kw)


def crash_and_recover(env, clock, script, *, setup):
    """Run until the injected crash, let the lease lapse, then resume on a new worker."""
    model = ScriptedModel(script)
    c = contract()
    first = env(model, "w1")
    first.submit(c)
    setup()
    with pytest.raises(Crash):
        first.run_next()
    assert env.store.get(c.task_id).status is TaskStatus.RUNNING
    clock.advance(61)
    second = env(model, "w2")
    record = second.run_next()
    assert record is not None and record.attempts == 2
    return c, record


SCRIPT = [plan(), call("write_note", text="hello"), final(summary="done")]


# --------------------------------------------------------- crash at tool boundaries


def test_crash_after_intent_before_effect_retries_once(env, clock):
    ext = env.external
    _, rec = crash_and_recover(
        env, clock, list(SCRIPT), setup=lambda: setattr(ext, "crash", "before_effect")
    )
    assert rec.status is TaskStatus.COMPLETED
    assert ext.effects("write_note") == 1
    assert len(set(ext.calls)) == 1  # same idempotency key both times


def test_crash_after_effect_before_outcome_is_deduplicated(env, clock):
    ext = env.external
    c, rec = crash_and_recover(
        env, clock, list(SCRIPT), setup=lambda: setattr(ext, "crash", "after_effect")
    )
    assert rec.status is TaskStatus.COMPLETED
    assert ext.effects("write_note") == 1 and len(ext.calls) == 2
    types = [e.event_type for e in env.store.events(c.task_id)]
    assert "task.resumed" in types and "action.retrying" in types


def test_crash_after_outcome_recorded_is_not_reinvoked(env, clock):
    ext = env.external
    c, rec = crash_and_recover(
        env, clock, list(SCRIPT), setup=lambda: setattr(env.store, "crash_after", "outcome")
    )
    assert rec.status is TaskStatus.COMPLETED
    assert ext.calls == [f"{c.task_id}:0"]  # replayed from the ledger, never called again
    assert "action.reconciled" in [e.event_type for e in env.store.events(c.task_id)]


def test_crash_while_checkpointing_resumes_from_previous_checkpoint(env, clock):
    ext = env.external
    _, rec = crash_and_recover(
        env, clock, list(SCRIPT), setup=lambda: setattr(env.store, "crash_after", "checkpoint:1")
    )
    assert rec.status is TaskStatus.COMPLETED
    assert ext.effects("write_note") == 1


def test_crash_before_first_checkpoint_restarts_cleanly(env, clock):
    _, rec = crash_and_recover(
        env,
        clock,
        [plan(), plan(), call("write_note", text="x"), final(summary="s")],
        setup=lambda: setattr(env.store, "crash_after", "checkpoint:0"),
    )
    assert rec.status is TaskStatus.COMPLETED
    assert env.external.effects("write_note") == 1


def test_non_idempotent_effect_reconciled_through_provider(env, clock):
    ext = ExternalService(reconcilable=True)
    ext.crash = "after_effect"
    model = ScriptedModel([plan(), call("send_payment", amount=5), final(summary="paid")])
    c = contract()
    env(model, "w1", tools=ext).submit(c)
    with pytest.raises(Crash):
        env(model, "w1", tools=ext).run_next()
    clock.advance(61)
    rec = env(model, "w2", tools=ext).run_next()
    assert rec.status is TaskStatus.COMPLETED
    assert ext.payments() == 1


def test_non_idempotent_unknown_outcome_escalates_until_resolved(env, clock):
    ext = env.external
    ext.crash = "after_effect"
    model = ScriptedModel([plan(), call("send_payment", amount=5), final(summary="paid")])
    c = contract()
    env(model, "w1").submit(c)
    with pytest.raises(Crash):
        env(model, "w1").run_next()
    clock.advance(61)
    rec = env(model, "w2").run_next()
    assert rec.status is TaskStatus.PAUSED and rec.status_reason == "uncertain_side_effect"
    assert rec.result.failure_report.uncertain_effects == ("send_payment#0",)
    assert ext.payments() == 1

    svc = env(model, "w3")
    with pytest.raises(InvalidTransition):
        svc.resume(c.task_id)
    svc.resolve(c.task_id, 0, "succeeded", resolved_by="operator", note="bank shows 1 payment")
    svc.resume(c.task_id)
    rec = svc.run_next()
    assert rec.status is TaskStatus.COMPLETED
    assert ext.payments() == 1  # never sent twice


def test_stale_worker_cannot_write_after_takeover(env, clock):
    model = ScriptedModel([plan(), call("write_note", text="x"), final(summary="s")])
    c = contract()
    stale = env(model, "stale")
    stale.submit(c)
    takeover: dict[str, Any] = {}

    def lose_lease():
        clock.advance(61)
        env.store.requeue_expired(3)
        takeover["lease"] = env.store.claim("fresh", 60, Capacity(4, 1))

    env.external.hooks["write_note"] = lose_lease
    assert stale.run_next() is None  # its outcome write was fenced off
    rec = env.store.get(c.task_id)
    assert rec.status is TaskStatus.RUNNING and rec.lease_owner == "fresh"
    assert rec.result is None


# ------------------------------------------------------------- priority contention


def test_queue_runs_by_priority_and_reprioritisation(env):
    order: list[str] = []

    def tracking(label):
        def step(req):
            order.append(label)
            return final(summary=label)

        return step

    model = ScriptedModel(
        [plan(), tracking("urgent"), plan(), tracking("raised"), plan(), tracking("normal")]
    )
    svc = env(model)
    svc.submit(contract(objective="normal"))
    low = svc.submit(contract(priority=Priority.LOW, objective="low"))
    svc.submit(contract(priority=Priority.URGENT, objective="urgent"))
    svc.reprioritise(low.task_id, Priority.HIGH)
    done = svc.drain()
    assert order == ["urgent", "raised", "normal"]
    assert all(r.status is TaskStatus.COMPLETED for r in done)


def test_reserved_director_capacity_under_contention(env, tmp_path):
    svc = env(ScriptedModel([plan(), final(summary="director done")]))
    svc.settings = ServiceSettings(lease_seconds=60, capacity=Capacity(2, 1))
    busy = svc.submit(contract(priority=Priority.URGENT))
    env.store.claim("other-worker", 60, Capacity(2, 1))  # one standard task occupies its slot
    assert env.store.get(busy.task_id).status is TaskStatus.RUNNING
    waiting = svc.submit(contract(priority=Priority.URGENT))
    director = svc.submit(contract(priority=Priority.LOW), "director")
    rec = svc.run_next()
    assert rec.task_id == director.task_id and rec.status is TaskStatus.COMPLETED
    assert svc.run_next() is None  # urgent standard work still may not take the reserved slot
    assert env.store.get(waiting.task_id).status is TaskStatus.QUEUED


# ------------------------------------------------------- controls and budgets


def test_director_pause_then_resume(env):
    c = contract()
    svc = env(
        ScriptedModel([plan(), call("write_note", text="a"), call("search"), final(summary="s")])
    )
    svc.submit(c)
    env.external.hooks["write_note"] = lambda: svc.pause(c.task_id)
    rec = svc.run_next()
    assert rec.status is TaskStatus.PAUSED and rec.status_reason == "director_pause"
    svc.resume(c.task_id)
    rec = svc.run_next()
    assert rec.status is TaskStatus.COMPLETED
    assert env.external.effects("write_note") == 1


def test_budget_exhaustion_pauses_and_extension_continues(env):
    c = contract(limits=Limits(max_steps=2, max_tool_calls=5))
    svc = env(
        ScriptedModel(
            [
                plan(),
                call("search"),
                call("search"),
                call("write_note", text="x"),
                final(summary="s"),
            ]
        )
    )
    svc.submit(c)
    rec = svc.run_next()
    assert rec.status is TaskStatus.PAUSED and rec.status_reason == "step_limit"
    svc.resume(c.task_id, BudgetExtension(steps=5))
    rec = svc.run_next()
    assert rec.status is TaskStatus.COMPLETED
    assert rec.result.resource_usage.steps == 4


def test_graceful_cancel_reports_completed_effects(env):
    c = contract()
    svc = env(ScriptedModel([plan(), call("write_note", text="a"), call("search")]))
    svc.submit(c)
    env.external.hooks["write_note"] = lambda: svc.cancel(c.task_id)
    rec = svc.run_next()
    assert rec.status is TaskStatus.CANCELLED
    assert rec.result.failure_report.completed_effects == ("write_note#0",)


def test_immediate_cancel_stops_before_next_external_action(env):
    c = contract()
    svc = env(ScriptedModel([plan(), call("search"), call("write_note", text="a")]))
    svc.submit(c)
    env.external.hooks["search"] = lambda: svc.cancel(c.task_id, immediate=True)
    rec = svc.run_next()
    assert rec.status is TaskStatus.CANCELLED
    assert env.external.effects("write_note") == 0


def test_cancel_queued_task(env):
    svc = env(ScriptedModel([]))
    rec = svc.submit(contract())
    assert svc.cancel(rec.task_id).status is TaskStatus.CANCELLED
    assert svc.run_next() is None


def test_repeated_write_conflicts_escalate(env):
    c = contract()
    svc = env(
        ScriptedModel(
            [plan(), call("update_record", v=1), call("update_record", v=2), final(summary="s")]
        )
    )
    svc.submit(c)
    conflict = ToolResult(ok=False, error="version mismatch", conflict=True)

    def always_conflict():
        env.external.hooks["update_record"] = always_conflict
        return conflict

    env.external.hooks["update_record"] = always_conflict
    rec = svc.run_next()
    assert rec.status is TaskStatus.PAUSED and rec.status_reason == "write_conflict"


def test_heartbeat_renews_the_lease_during_long_steps(env):
    import threading

    svc = env(ScriptedModel([plan(), call("search"), final(summary="s")]))
    svc.settings = ServiceSettings(lease_seconds=3, capacity=Capacity(4, 1))
    renewed = threading.Event()
    original = env.store.renew

    def spy(lease, seconds):
        renewed.set()
        return original(lease, seconds)

    env.store.renew = spy
    env.external.hooks["search"] = lambda: renewed.wait(5)
    c = svc.submit(contract())
    assert svc.run_next().status is TaskStatus.COMPLETED
    assert renewed.is_set(), "lease was never renewed while the step ran"
    assert env.store.get(c.task_id).lease_owner is None


def test_events_and_checkpoints_are_durable(env):
    c = contract()
    svc = env(ScriptedModel([plan(), call("search"), final(summary="s")]))
    svc.submit(c)
    svc.run_next()
    types = [e.event_type for e in env.store.events(c.task_id)]
    assert types[0] == "task.received" and types[-1] == "task.completed"
    assert env.store.latest_checkpoint(c.task_id).sequence == 1  # after plan, after step 1
    assert [a.record.outcome for a in env.store.actions(c.task_id)] == [ActionOutcome.SUCCEEDED]
    assert env.store.get(c.task_id).control is Control.NONE
