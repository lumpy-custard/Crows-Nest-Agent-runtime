# ADR-38: Durable task store and execution service

**Date:** 2026-12-03

**Status:** Proposed; resolves the "durable store" and "queue implementation" open decisions in BUILD-PLAN.md for Phase 3.

## Context
ADR-09, ADR-10, ADR-14 and ADR-32 require durable checkpoints, safe resume without repeated side effects, priority scheduling with capacity reserved for directors, pause and resume by a director, and cancellation that reports completed effects. The operator asked for SQLite to start with, built so PostgreSQL can follow. The runtime must stay usable without Crows Nest (ADR-19). See [system context and glossary](../SYSTEM-CONTEXT.md).

## Decision
- **Core stays storage-free.** The loop talks only to a `Journal` port. It records each action's intent before invoking the tool and its outcome after, writes a checkpoint at every step boundary (transcript, plan, usage, ledger position, configuration version), and reads director controls between steps. On resume it restores the last checkpoint and reconciles actions recorded after it:
  - resolved actions are replayed from the ledger, not re-invoked;
  - intended actions are retried with the same idempotency key only for idempotent tools, reconciled through the provider when it can report what happened, and otherwise escalated as uncertain;
  - a task with an unresolved uncertain action cannot resume until a person records the real outcome (`resolve`, with who and why).
- **One `TaskStore` interface** holds the queue, leases, action ledger, checkpoints and event journal. `SQLiteTaskStore` is the first implementation: portable SQL, numbered migrations, WAL, `synchronous=FULL`, `BEGIN IMMEDIATE` for every write. A PostgreSQL store must pass the same conformance suite (`tests/test_store_conformance.py`) before use. Its likely claim strategy is `SELECT … FOR UPDATE SKIP LOCKED`.
- **Leases with fencing tokens.** Claiming a task increments its lease token. Every worker write names its lease and is refused (`LeaseLost`) if the task was taken over. A heartbeat thread renews the lease while an attempt runs. Lapsed leases return the task to the queue. After `max_attempts` lapses it pauses for a director instead of looping.
- **Scheduling.** Highest priority first, then oldest. `reserved_for_directors` slots are never used by standard work. Directors may reprioritise queued work.
- **Controls.** Pause takes effect at the next step boundary. Graceful cancel finishes the current step. Immediate cancel stops before any further external action. Resume can grant extra steps, tool calls or tokens. Every stop produces a failure report listing completed and uncertain effects.
- **Workers.** A new attempt removes any worker container left by an earlier attempt of the same task before starting its own.
- **CLI.** `submit`, `work`, `tasks`, `pause`, `cancel`, `resume`, `resolve`, `priority`; `show` reads from the store as well as from result files.

## Consequences
- One host, one database file: SQLite is enough for local single-host operation. Multi-host workers need PostgreSQL.
- Exactly-once effects are guaranteed only for idempotent tools or tools that can reconcile by idempotency key. Others escalate to a person, by design.
- The no-progress guard's repeat counter is not checkpointed, so a resumed attempt starts counting again.
- A crashed attempt's scratch `/workspace` directory stays on disk until retention cleanup (Phase 6).
- The transcript is stored whole in each checkpoint until context compaction (FR12) arrives.

## Verification
- `tests/test_store_conformance.py`: queue order, director reservation, fencing, lease expiry, controls, resolution, concurrent claims from several connections.
- `tests/test_durable_execution.py`: crashes before the effect, after the effect, after the outcome is recorded, while checkpointing and before the first checkpoint; non-idempotent reconciliation and escalation; a stale worker fenced off; priority contention; pause, resume, budget extension, both cancels, write conflicts, heartbeat renewal.
- `tests/test_cli.py`: service commands end to end, and a real worker process killed with SIGKILL mid-task, then resumed by a second process.
- Docker: a new attempt reaps a stale worker of the same task.
