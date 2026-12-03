# ADR-42: Pilot hardening: operations, retention, packaging and release

**Date:** 2026-12-03

**Status:** Proposed; implements the Phase 6 scope in BUILD-PLAN.md. Pilot readiness itself is a human review (see [PILOT-READINESS.md](../PILOT-READINESS.md)).

## Context
Phase 6 prepares the runtime for a supervised pilot:
- observability;
- retention and redaction;
- load profiling;
- runbooks;
- deployment packaging;
- regression and adversarial tests.

Its exit gate asks for human-reviewed pilot readiness, an approved release and rollback procedure, and established SLO targets. Constraints:
- the durable store is single-host SQLite (ADR-38);
- workers need a Docker daemon (ADR-36);
- secrets must stay out of models, workers, events and logs (ADR-41).

## Decision
- **Observability without content.**
  - `serve` exposes `/metrics` in the Prometheus text format on the intake listener. Gauges come from the durable store, so every process reports the same truth:
    - tasks by state and oldest queued age;
    - expired leases;
    - pending approvals, questions and uncertain actions;
    - journal size, Backbone publish lag and refused events;
    - deliveries by outcome.
  - Counters cover this process's attempts, durations, tokens, tool calls and worker errors.
  - Labels are bounded identifiers (states, outcomes, reasons). Task text, identities and secrets never appear.
  - `status` prints the same picture and exits 1 when something needs a person.
  - `serve --log-format json` writes one JSON object per line, and health probes log at debug level.
- **Retention as configuration, applied on demand.**
  - `retention:` sets day windows for:
    - checkpoints (model transcripts, the most sensitive record, needed only to resume);
    - journal events;
    - whole finished tasks;
    - delivery records;
    - worker outputs and result files.
  - `prune` applies the windows, as a dry run unless `--apply`.
  - Only completed, failed and cancelled tasks are touched.
  - With Backbone publishing on, events not yet offered to Backbone are kept. A task is kept until its events are gone.
  - Redaction remains preventive: secrets are scrubbed before they are recorded (ADR-41, ADR-34). Pruning removes content once its purpose has passed.
- **Backups and rollback safety.**
  - `backup FILE` makes a consistent online copy using the SQLite backup API, checks its integrity, sets mode 0600 and refuses to overwrite.
  - A release refuses to start on a database migrated by a newer release (`SchemaTooNew`). Rolling back therefore means restoring the pre-upgrade backup, never running old code on a new schema.
- **Packaging.**
  - `docker/runtime.Dockerfile` builds a non-root (uid 10001) image with the static Docker CLI only (no daemon) and a health check.
  - `deploy/compose.yaml` runs it with a read-only root filesystem, no capabilities, `no-new-privileges`, and a localhost-bound intake by default. Configuration and secrets are mounted read-only, and the worker workspace is mounted at the same path inside the container and on the host.
  - `deploy/systemd/agent-runtime.service` is the host alternative, with systemd sandboxing.
  - **Rootless Docker** is the supported worker daemon for the pilot. A rootful socket would make the runtime root-equivalent on the host.
- **Load profile.**
  - `tools/load_profile.py` (`make load-profile`) drives the real `serve` process with a stub model and a fake Backbone that validates against the Backbone schemas.
  - It found and fixed two problems:
    - the stdlib HTTP backlog of 5 added about 1 s to bursts of deliveries;
    - `serve --workers N` above `max_concurrent` silently idled workers. `serve` now says so.
- **Adversarial tests** (`tests/test_adversarial.py`) cover:
  - replayed and racing deliveries;
  - spoofed sources and cross-director control;
  - hostile bodies (deep nesting now gets a final 400 instead of a dropped connection that Backbone would redeliver forever);
  - stalled clients (a socket read timeout now applies);
  - model-chosen endpoints;
  - oversized service responses;
  - answers posing as approvals.
- **Release, rollback and SLOs** are documented in [RELEASE.md](../RELEASE.md) and [SLO.md](../SLO.md). Operations are documented in [RUNBOOK.md](../RUNBOOK.md).

## Consequences
- Pilot scale is one host. Throughput is bounded by worker slots and model latency, not by runtime overhead (about 4 ms of overhead per task measured). PostgreSQL (ADR-38) is the path to more than one host.
- Retention is applied by a scheduled `prune`, not continuously. Until a window is configured, data is kept forever.
- Metrics are pulled from the intake listener, so they share its exposure. Keep both on the delivery network.
- Pilot readiness, the release procedure and the SLO targets need human sign-off before the pilot starts.
