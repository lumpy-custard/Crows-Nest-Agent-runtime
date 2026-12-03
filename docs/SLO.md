# Service level objectives (pilot)

**Status:** Targets approved by the platform owner, 2026-12-03 (Phase 6 exit gate, ADR-42). The baseline below was measured on one development host. Re-baseline on the pilot host with `make load-profile` before the pilot starts.

The runtime's own objectives exclude model time. How long a model takes depends on the LLM Gateway and the model, so the end-to-end objectives below are stated per model turn.

## Objectives

| # | Objective | Target (30-day window) | Measured by |
|---|---|---|---|
| 1 | Intake availability: `/ready` answers 200 | 99.5% of 1-minute probes | Blackbox probe |
| 2 | Intake latency: delivery answered | p99 < 250 ms | Backbone delivery logs; load profile |
| 3 | No lost work: accepted tasks reach a final or paused state, or stay queued | 100% (excluding disaster restore, see 8) | `tasks` reconciliation against `deliveries{outcome="accepted"}` |
| 4 | Queue wait while below capacity | p95 < 30 s from accepted to first attempt | `oldest_queued_seconds` alert at 300 s |
| 5 | Runtime overhead per model turn | p95 < 100 ms beyond model latency | Load profile: `end_to_end` vs `ideal` |
| 6 | Results published to Backbone | 99% of terminal events within 60 s; 0 refused | `publish_lag_events`, `publish_failures` |
| 7 | Recovery after a crash | Interrupted tasks resume within `lease_seconds` + 60 s | `expired_leases` returns to 0 |
| 8 | Data loss on disaster restore (RPO) | ≤ 24 h (daily backup); ≤ 1 h if backups run hourly | Backup schedule; monthly restore test |
| 9 | Time to restore service (RTO) | ≤ 1 h from decision to restore | Monthly restore test |

Human response objectives (operational, not system):
- uncertain actions are resolved within 1 business day;
- approvals and questions are answered within 4 business hours, or the director is told.

## Baseline (2026-12-03, development host, SQLite, stub model)
Measured with `tools/load_profile.py`: the real `serve` process and real HTTP deliveries, with Backbone publishing validated against the Backbone schemas.

| Profile | Tasks | Workers | Model latency per turn | Throughput (ideal) | End-to-end p50 / p95 | Intake p50 / p99 | Published |
|---|---|---|---|---|---|---|---|
| A | 200 | 4 | 0.2 s | 9.7 tasks/s (10.0) | 10.5 s / 19.4 s* | 9 ms / 14 ms | 200/200 |
| B | 400 | 16 | 0.2 s | 38.9 tasks/s (40.0) | 5.2 s / 9.5 s* | 20 ms / 36 ms | 400/400 |
| C | 300 | 4 | 0 s | 354 tasks/s | 0.17 s / 0.18 s | 39 ms / 46 ms | 300/300 |

\* End-to-end includes the queue wait of a burst submitted all at once. Each task takes two model turns.

Findings:
- **Runtime overhead.** About 4 ms per task (profile C). Throughput reaches 97% of the ideal set by worker slots and model latency (A, B), so capacity is set by `max_concurrent` and the model, not the runtime.
- **Database growth.** About 21–32 KB per two-turn task, WAL included. This grows with transcript length; retention keeps it bounded (RUNBOOK section 5).
- **No errors.** No worker errors, Backbone refusals or lost tasks in any profile. Shutdown under load was clean.
- **Fixed during profiling.** An intake p99 of about 1 s under bursts (listen backlog 5 → 128). Workers above `max_concurrent` idled silently; `serve` now warns.

## Error budget policy
- When an objective's budget for the window is spent, releases other than fixes pause until it recovers.
- A breach of objective 3 (lost work) or any secret exposure stops the pilot pending review.
