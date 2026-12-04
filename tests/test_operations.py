"""Phase 6: observability, retention and backup (ADR-42)."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import urllib.request
from datetime import timedelta
from uuid import uuid4

import pytest
from conftest import make_contract
from test_store_conformance import WIDE, ManualClock, _intent, _result

from crowsnest_runtime.cli import _JsonFormatter, main
from crowsnest_runtime.core.contracts import (
    ActionOutcome,
    Event,
    ResourceUsage,
    Result,
    TaskStatus,
    ValidationStatus,
)
from crowsnest_runtime.core.journal import StoredAction
from crowsnest_runtime.integration.intake import DeliveryHandler, IntakeConfig, make_server
from crowsnest_runtime.integration.metrics import ProcessMetrics, render
from crowsnest_runtime.state import SchemaTooNew, SQLiteTaskStore, TaskNotFound


@pytest.fixture
def clock():
    return ManualClock()


@pytest.fixture
def store(tmp_path, clock):
    s = SQLiteTaskStore(tmp_path / "state.db", clock=clock)
    s.migrate()
    yield s
    s.close()


def _finish(store, status=TaskStatus.COMPLETED, reason="done", events=2):
    c = make_contract()
    store.enqueue(c, "standard")
    lease = store.claim("w", 60, WIDE)
    store.record_action(lease, StoredAction(_intent(0, ActionOutcome.SUCCEEDED), {"a": 1}))
    for i in range(events):
        store.append_event(
            Event(
                task_id=c.task_id,
                correlation_id=c.correlation_id,
                actor_id="agent:x",
                timestamp=store._clock.now(),
                sequence=i,
                event_type="task.started",
            )
        )
    if status is TaskStatus.COMPLETED:
        result = Result(
            task_id=c.task_id,
            attempt_id=uuid4(),
            status=status,
            deliverables={"summary": "x"},
            resource_usage=ResourceUsage(),
            validation_status=ValidationStatus.PASSED,
        )
    else:
        result = _result(c.task_id, status=status, reason=reason)
    store.finish(lease, result)
    return c.task_id


def test_stats_and_metrics(store, clock):
    _finish(store, TaskStatus.PAUSED, "awaiting_approval")
    store.enqueue(make_contract(), "standard")
    clock.advance(42)
    stats = store.stats()
    assert stats["tasks"]["queued"] == 1 and stats["tasks"]["paused"] == 1
    assert stats["oldest_queued_seconds"] == 42
    assert stats["publish_lag"] is None
    pm = ProcessMetrics()
    rec = store.get(store.list_tasks(TaskStatus.PAUSED)[0].task_id)
    pm.record_attempt(rec, 3.2)
    text = render(stats, pm)
    assert 'crowsnest_runtime_tasks{status="queued"} 1' in text
    assert "crowsnest_runtime_oldest_queued_seconds 42" in text
    assert 'crowsnest_runtime_attempts_total{reason="awaiting_approval",status="paused"} 1' in text
    assert 'crowsnest_runtime_attempt_seconds_bucket{le="5"} 1' in text
    assert 'crowsnest_runtime_attempt_seconds_bucket{le="1"} 0' in text
    # Every sample line is "name{labels} value" with a numeric value.
    for line in text.splitlines():
        if line and not line.startswith("#"):
            float(line.rsplit(" ", 1)[1])


def test_metrics_never_carry_free_text():
    pm = ProcessMetrics()

    class R:
        status = TaskStatus.FAILED
        status_reason = 'x" injected\nlabel{a="b"}'
        result = None

    pm.record_attempt(R(), 1)
    text = render(
        {
            "tasks": {},
            "oldest_queued_seconds": 0,
            "expired_leases": 0,
            "awaiting_approval": 0,
            "awaiting_input": 0,
            "uncertain_actions": 0,
            "events": 0,
            "publish_lag": None,
            "publish_failures": 0,
            "deliveries": {},
        },
        pm,
    )
    assert 'reason="other"' in text and "injected" not in text


def test_metrics_endpoint(store):
    cfg = IntakeConfig(port=0)
    server = make_server(
        DeliveryHandler(store, cfg), cfg, metrics=lambda: render(store.stats(), ProcessMetrics())
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/metrics"
        with urllib.request.urlopen(url) as resp:
            assert resp.headers["Content-Type"].startswith("text/plain")
            assert "crowsnest_runtime_tasks" in resp.read().decode()
    finally:
        server.shutdown()
        server.server_close()


def test_prune_only_finished_tasks(store, clock):
    old_done = _finish(store)
    old_paused = _finish(store, TaskStatus.PAUSED, "awaiting_input")
    clock.advance(10 * 86_400)
    recent = _finish(store)
    cutoff = clock.now() - timedelta(days=5)

    dry = store.prune(checkpoints_before=cutoff, tasks_before=cutoff)
    assert dry["tasks"] == 1 and dry["actions"] == 1 and dry["events"] == 2
    assert store.get(old_done).status is TaskStatus.COMPLETED  # dry run changed nothing

    done = store.prune(tasks_before=cutoff, apply=True)
    assert done["tasks"] == 1
    with pytest.raises(TaskNotFound):
        store.get(old_done)
    assert store.get(old_paused).status is TaskStatus.PAUSED
    assert store.events(old_paused) and store.actions(old_paused)
    assert store.get(recent).status is TaskStatus.COMPLETED


def test_prune_keeps_events_backbone_has_not_seen(store, clock):
    task = _finish(store, events=3)
    clock.advance(10 * 86_400)
    cutoff = clock.now()
    store.advance_publish_cursor("backbone", 1)  # only the first event was offered
    out = store.prune(events_before=cutoff, tasks_before=cutoff, publishing=True, apply=True)
    assert out["events"] == 1
    assert len(store.events(task)) == 2
    assert store.get(task).status is TaskStatus.COMPLETED  # kept until its events are out
    store.advance_publish_cursor("backbone", 99)
    store.prune(tasks_before=cutoff, publishing=True, apply=True)
    with pytest.raises(TaskNotFound):
        store.get(task)


def test_prune_and_backup_commands(tmp_path, capsys):
    (tmp_path / "runtime.yaml").write_text(
        "agents_dir: null\nresults_dir: results\n"
        "service: {store: {path: state/rt.db}}\n"
        "retention: {checkpoints_days: 0, tasks_days: 30, outputs_days: 30}\n"
    )
    cfg = ["-c", str(tmp_path / "runtime.yaml")]
    s = SQLiteTaskStore(tmp_path / "state" / "rt.db")
    s.migrate()
    s.enqueue(make_contract(), "standard")
    s.close()
    assert main(["prune", *cfg]) == 0
    out = capsys.readouterr().out
    assert "would remove" in out and "dry run" in out

    backup = tmp_path / "backups" / "rt-1.db"
    assert main(["backup", str(backup), *cfg]) == 0
    assert oct(backup.stat().st_mode & 0o777) == "0o600"
    db = sqlite3.connect(backup)
    assert db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
    db.close()
    assert main(["backup", str(backup), *cfg]) == 1  # refuses to overwrite
    assert "already exists" in capsys.readouterr().err


def test_status_command(tmp_path, capsys):
    (tmp_path / "runtime.yaml").write_text(
        "agents_dir: null\nservice: {store: {path: state/rt.db}}\n"
    )
    cfg = ["-c", str(tmp_path / "runtime.yaml")]
    assert main(["status", *cfg]) == 0
    assert "tasks:              none" in capsys.readouterr().out
    assert main(["status", "--json", *cfg]) == 0
    assert json.loads(capsys.readouterr().out)["uncertain_actions"] == 0


@pytest.mark.parametrize(
    ("problems", "expected"),
    [
        ({}, 0),
        ({"expired_leases": 1}, 1),
        ({"uncertain_actions": 1}, 1),
        ({"publish_failures": 1}, 1),
        ({"expired_leases": 2, "uncertain_actions": 1, "publish_failures": 3}, 1),
    ],
    ids=["healthy", "expired-lease", "uncertain-action", "publish-failure", "multiple"],
)
def test_status_exit_code_is_the_same_for_text_and_json(
    tmp_path, capsys, monkeypatch, problems, expected
):
    # P6-01: `status --json` returned 0 while attention was needed.
    healthy = SQLiteTaskStore.stats
    monkeypatch.setattr(SQLiteTaskStore, "stats", lambda self: {**healthy(self), **problems})
    (tmp_path / "runtime.yaml").write_text(
        "agents_dir: null\nservice: {store: {path: state/rt.db}}\n"
    )
    cfg = ["-c", str(tmp_path / "runtime.yaml")]
    assert main(["status", *cfg]) == expected
    capsys.readouterr()
    assert main(["status", "--json", *cfg]) == expected
    out = json.loads(capsys.readouterr().out)
    for key, value in problems.items():
        assert out[key] == value


def test_status_json_flags_a_real_expired_lease(tmp_path, capsys):
    # The acceptance scenario: a worker's lease lapsed in the database itself.
    s = SQLiteTaskStore(tmp_path / "state" / "rt.db", clock=ManualClock())  # clock in the past
    s.migrate()
    s.enqueue(make_contract(), "standard")
    assert s.claim("w", 60, WIDE) is not None
    s.close()
    (tmp_path / "runtime.yaml").write_text(
        "agents_dir: null\nservice: {store: {path: state/rt.db}}\n"
    )
    cfg = ["-c", str(tmp_path / "runtime.yaml")]
    assert main(["status", *cfg]) == 1
    capsys.readouterr()
    assert main(["status", "--json", *cfg]) == 1
    assert json.loads(capsys.readouterr().out)["expired_leases"] == 1


def test_json_log_lines():
    rec = logging.LogRecord("crowsnest", logging.INFO, __file__, 1, "hello %s", ("world",), None)
    line = json.loads(_JsonFormatter().format(rec))
    assert line["message"] == "hello world" and line["level"] == "info"


def test_retention_config_is_checked(tmp_path):
    from crowsnest_runtime.config import ConfigError, load_config

    (tmp_path / "runtime.yaml").write_text(
        "agents_dir: null\nretention: {events_days: 90, tasks_days: 30}\n"
    )
    with pytest.raises(ConfigError, match="cannot exceed tasks_days"):
        load_config(tmp_path / "runtime.yaml")


def test_older_release_refuses_a_newer_schema(tmp_path, capsys):
    # Rollback safety: a binary must not run on a schema it does not understand.
    db_path = tmp_path / "state" / "rt.db"
    s = SQLiteTaskStore(db_path)
    s.migrate()
    s.close()
    db = sqlite3.connect(db_path)
    db.execute("INSERT INTO schema_migrations VALUES ('0099_future', 'x')")
    db.commit()
    db.close()
    with pytest.raises(SchemaTooNew, match="0099_future"):
        SQLiteTaskStore(db_path).migrate()
    (tmp_path / "runtime.yaml").write_text(
        "agents_dir: null\nservice: {store: {path: state/rt.db}}\n"
    )
    assert main(["status", "-c", str(tmp_path / "runtime.yaml")]) == 1
    assert "pre-upgrade backup" in capsys.readouterr().err
