-- Durable agent definition registry (ADR-40). Portable SQL, as in 0001.

CREATE TABLE definitions (
    name              TEXT    NOT NULL,
    version           INTEGER NOT NULL,
    digest            TEXT    NOT NULL,
    definition_json   TEXT    NOT NULL,
    status            TEXT    NOT NULL,
    proposed_by       TEXT    NOT NULL,
    rationale         TEXT    NOT NULL DEFAULT '',
    created_at        TEXT    NOT NULL,
    updated_at        TEXT    NOT NULL,
    PRIMARY KEY (name, version)
);

CREATE TABLE evaluations (
    evaluation_id     INTEGER PRIMARY KEY,
    name              TEXT    NOT NULL,
    version           INTEGER NOT NULL,
    definition_digest TEXT    NOT NULL,
    suite             TEXT    NOT NULL,
    suite_digest      TEXT    NOT NULL,
    passed            INTEGER NOT NULL,
    report_json       TEXT    NOT NULL,
    recorded_at       TEXT    NOT NULL,
    FOREIGN KEY (name, version) REFERENCES definitions (name, version)
);

CREATE TABLE definition_history (
    entry_id          INTEGER PRIMARY KEY,
    name              TEXT    NOT NULL,
    version           INTEGER NOT NULL,
    action            TEXT    NOT NULL,
    actor             TEXT    NOT NULL,
    note              TEXT    NOT NULL DEFAULT '',
    at                TEXT    NOT NULL,
    FOREIGN KEY (name, version) REFERENCES definitions (name, version)
);

CREATE INDEX evaluations_by_definition ON evaluations (name, version, evaluation_id);
CREATE INDEX history_by_definition ON definition_history (name, version, entry_id);
