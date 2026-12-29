# Pilot readiness review

**Status:** Reviewed by the platform owner on 2026-12-03. The decisions are recorded below; governed registration and the director client change are in progress, owned by the platform owner. This checklist is the Phase 6 exit gate: "Human-reviewed pilot readiness; approved release and rollback procedure; target SLOs established." Engineering has prepared the evidence. The decisions marked **Decision** belong to the platform owner.

## Evidence prepared (engineering)
- [x] **Phases 1–6 implemented and merged**, each through a reviewed PR verified from a clean worktree.
- [x] **Automated suites pass:**
  - unit, integration and end-to-end (`make test`);
  - Docker isolation (`make test-docker`);
  - Backbone compatibility (`make certify`);
  - adversarial boundary tests (`tests/test_adversarial.py`).
- [x] **Security invariants are covered by tests:**
  - credentials never reach models, workers, events or logs;
  - workers have no network;
  - redirects are never followed, and endpoints come only from configuration;
  - approvals and activation are human only;
  - directors are scoped;
  - deliveries are idempotent;
  - hostile bodies get final answers.
- [x] **Result integrity (Phase 4.1, ADR-43).** The runtime reads and hashes file deliverables itself, and registered checks recompute results in isolated workers. Every failure from the Phase 4 acceptance run has a regression test (`tests/test_result_integrity.py`). The Phase 4 acceptance harness needs one update: its probes must run with an execution environment, because file deliverables without one are now rejected before running (`environment_unavailable`).
- [x] **Authoritative source integrity (Phase 4.4, ADR-46).** Mandatory controls for any workflow validated against source data:
  - its checks declare the data as `input` parameters;
  - the task grants those workspaces read-only;
  - nothing the agent writes shares a workspace with them;
  - `execution.input_evidence` limits are sized for the data;
  - snapshot storage and `prune` retention are monitored (RUNBOOK section 5).

  The agent and checks work on one immutable snapshot, taken before the agent starts and bound to the task. P4.3-01 has regression tests (`tests/test_source_integrity.py`). Acceptance probes now meet `protected_input_conflict` at admission and `input_unavailable` before the agent runs.
- [x] **Mandatory validation coverage (Phase 4.3, ADR-45).** Checks cover what the operator mandates: coverage parameters are fixed, their deliverables must be declared, required and verified files, and a pass must confirm every one by evidence hash. P4.2-01 and the VAL-18 checklist have regression tests (`tests/test_validation_coverage.py`). Acceptance probes now meet two new rejection reasons at admission: `invalid_check_params` and `insufficient_validation_coverage`.
- [x] **Validation integrity (Phase 4.2, ADR-44).** Report figures are bound to their fields and signed, and check parameters are bounded by the operator at admission. The Phase 4.1 defects P4.1-01 and P4.1-02 have regression tests (`tests/test_validation_integrity.py`). The Phase 4.1 acceptance harness needs one update: the tolerance probe is now refused before it runs, with `invalid_check_params`.
- [x] **Observability:** `/metrics`, `status`, JSON logs, and an alert table ([RUNBOOK.md](RUNBOOK.md)).
- [x] **Retention and redaction:** `retention:` and `prune`, with secrets scrubbed before they are recorded.
- [x] **Backups and restore:** `backup`, the restore procedure, and a guard that stops an older release from running on a newer schema.
- [x] **Packaging:** a non-root image with a hardened compose file, and a systemd unit.
- [x] **Load baseline** ([SLO.md](SLO.md)).
- [x] **Proposed procedures:** release and rollback ([RELEASE.md](RELEASE.md)) and SLO targets ([SLO.md](SLO.md)).

## Decisions (2026-12-03, platform owner)
| # | Topic | Decision |
|---|---|---|
| 1 | Delivery authentication | Accepted for the pilot with the intake bound to the Backbone delivery network and remote approvals off. Authentication is requested from Backbone in [Crows-Nest-Backbone#123](https://github.com/lumpy-custard/Crows-Nest-Backbone/issues/123). |
| 2 | Governed registration and grants | Owner will do this. |
| 3 | Director client change (Interface Agent) | Owner will do this. |
| 4 | Rootless Docker on the pilot host | Accepted. |
| 5 | Retention windows | Deferred until an archive process exists. No `retention:` is configured, so `prune` deletes nothing. Backups continue. |
| 6 | Release and rollback procedure, SLO targets, pilot scope | Approved. Pilot scope is fixed with the registration in item 2. |

## Decisions that were put to the platform owner
1. **Delivery authentication (ADR-41).**
   - The gap: Backbone posts deliveries without authentication, so anything that can reach the intake can act as a director within that director's limits.
   - Options:
     - (a) accept for the pilot with the intake bound to the Backbone delivery network only (current default; remote approvals off);
     - (b) add authenticated delivery to Backbone first, which is a Backbone change.
2. **Governed registration.** Approve `service.yaml` registration, `service/agent-runtime` workload enrollment and the event grants. Grant the Broker capabilities to be offered (e.g. `librarian.retrieve`, `librarian.proposal.create`) through the governed environment manifest.
3. **Director client change.** Schedule the Interface Agent change so Penny and AVA publish `agent-runtime.*` requests and consume the results.
4. **Worker daemon.** Provide rootless Docker for the runtime user on the pilot host. The alternative is to accept the documented risk of a rootful socket (not recommended).
5. **Retention windows.** Approve or adjust the starting point in RUNBOOK section 5. Until approved, nothing is pruned.
6. **Approve [RELEASE.md](RELEASE.md) and the SLO targets in [SLO.md](SLO.md).**
7. **Pilot scope.**
   - Which directors take part.
   - Which agent definitions are active.
   - Which tools are offered.
   - The global policy limits (budgets, approval thresholds).

## Pilot host checklist (operations)
- [ ] Rootless Docker for `agent-runtime` with cgroup controller delegation, and the worker image built on it. `make test-docker` passes on the host with `DOCKER_HOST` set to that daemon (ADR-47: the suite runs on either daemon).
- [ ] The production host's SELinux allows the runtime container (`label=disable`) to reach the rootless socket, and nothing else changes. Needs the platform owner's approval (ADR-47).
- [x] Stage A verified: container healthy, intake refuses tasks, `status` shows no tasks. (Stage A acceptance report, 2026-12-27.)
- [ ] Stage B (connectivity only, ADR-49) verified: Backbone `connected` for 24 h, with Backbone-side evidence that the runtime's certificate was verified (`connected` alone does not prove it, ADR-49); admission closed; no new reachability beyond the boundary, DNS included.
- [ ] Vault Agent renders secrets to `/run/agent-runtime/secrets` with mode 0600; mTLS certificates for Backbone are in place.
- [ ] `crowsnest-runtime validate` shows no warnings, and its notes have been read.
- [ ] `make load-profile` re-baselined on the host and recorded in SLO.md.
- [ ] Probes, scraping and alerts configured as in RUNBOOK section 2.
- [ ] Backup timer running; one restore tested on a scratch host.
- [ ] One synthetic task delegated by each pilot director completes end to end.

## Sign-off
| Role | Name | Date | Decision |
|---|---|---|---|
| Platform owner | | | |
| Operations | | | |
