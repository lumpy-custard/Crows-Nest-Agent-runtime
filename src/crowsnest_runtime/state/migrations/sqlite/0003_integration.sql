-- Crows Nest integration state (ADR-41).

-- How far each publisher has read the event journal. Publishing is
-- at-least-once and idempotent by event id, so the cursor only moves forward
-- after Backbone has accepted (or already holds) an event.
CREATE TABLE publish_cursors (
    name        TEXT    PRIMARY KEY,
    position    INTEGER NOT NULL,
    updated_at  TEXT    NOT NULL
);

-- Events Backbone refused permanently. Kept for operators, never retried blindly.
CREATE TABLE publish_failures (
    name         TEXT    NOT NULL,
    position     INTEGER NOT NULL,
    event_id     TEXT    NOT NULL,
    error        TEXT    NOT NULL,
    recorded_at  TEXT    NOT NULL,
    PRIMARY KEY (name, position)
);

-- Every delivery received, by Backbone event id. Deliveries are at-least-once,
-- so a repeat is answered from here instead of acting twice.
CREATE TABLE inbox (
    event_id        TEXT  PRIMARY KEY,
    event_type      TEXT  NOT NULL,
    source_service  TEXT  NOT NULL,
    outcome         TEXT  NOT NULL,
    detail          TEXT  NOT NULL,
    task_id         TEXT,
    received_at     TEXT  NOT NULL
)
