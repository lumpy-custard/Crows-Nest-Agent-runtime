-- Durable runtime state (ADR-38). Kept to portable SQL so the PostgreSQL
-- migration can mirror it: TEXT -> text/jsonb/timestamptz, INTEGER -> bigint.
-- Timestamps are UTC ISO-8601 strings with fixed width, so they sort correctly.

CREATE TABLE tasks (
    task_id           TEXT    PRIMARY KEY,
    correlation_id    TEXT    NOT NULL,
    director_id       TEXT    NOT NULL,
    status            TEXT    NOT NULL,
    status_reason     TEXT,
    priority          INTEGER NOT NULL,
    capacity_class    TEXT    NOT NULL CHECK (capacity_class IN ('director', 'standard')),
    queue_seq         INTEGER NOT NULL,
    attempts          INTEGER NOT NULL DEFAULT 0,
    contract_json     TEXT    NOT NULL,
    result_json       TEXT,
    control           TEXT    NOT NULL DEFAULT 'none',
    extra_steps       INTEGER NOT NULL DEFAULT 0,
    extra_tool_calls  INTEGER NOT NULL DEFAULT 0,
    extra_tokens      INTEGER NOT NULL DEFAULT 0,
    lease_owner       TEXT,
    lease_token       INTEGER NOT NULL DEFAULT 0,
    lease_expires_at  TEXT,
    created_at        TEXT    NOT NULL,
    updated_at        TEXT    NOT NULL,
    version           INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX tasks_runnable ON tasks (status, priority, queue_seq);
CREATE INDEX tasks_leases ON tasks (status, lease_expires_at);

CREATE TABLE actions (
    task_id          TEXT    NOT NULL REFERENCES tasks (task_id),
    sequence         INTEGER NOT NULL,
    action_id        TEXT    NOT NULL,
    tool             TEXT    NOT NULL,
    side_effect      INTEGER NOT NULL,
    idempotency_key  TEXT    NOT NULL,
    outcome          TEXT    NOT NULL,
    detail           TEXT    NOT NULL DEFAULT '',
    arguments_json   TEXT    NOT NULL,
    output_json      TEXT,
    resolved_by      TEXT,
    recorded_at      TEXT    NOT NULL,
    PRIMARY KEY (task_id, sequence)
);

CREATE TABLE checkpoints (
    task_id          TEXT    NOT NULL REFERENCES tasks (task_id),
    sequence         INTEGER NOT NULL,
    checkpoint_json  TEXT    NOT NULL,
    created_at       TEXT    NOT NULL,
    PRIMARY KEY (task_id, sequence)
);

CREATE TABLE events (
    position     INTEGER PRIMARY KEY,
    event_id     TEXT    NOT NULL UNIQUE,
    task_id      TEXT    NOT NULL,
    event_type   TEXT    NOT NULL,
    event_json   TEXT    NOT NULL
);

CREATE INDEX events_by_task ON events (task_id, position);
