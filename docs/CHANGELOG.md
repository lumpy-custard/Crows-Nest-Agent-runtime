# Changelog

## [0.10.0] — 2026-12-30 (tag `v0.10.0` → f44a35e) — Stage B: Backbone connectivity only

### Documentation after the tag (main only, not in `v0.10.0`)
- Security register:
    - SEC-04: the worker daemon gave its workers network access (ansible-infra-Crows-Nest#238). It was a mandatory Stage B gate, and it closed on 2026-12-30: #239 was merged and converged in production.
    - SEC-05: the Backbone client key is readable by the runtime's own uid. The owner accepted it on 2026-12-30 as a conditional residual risk, for connectivity-only Stage B. Independent Backbone authorisation of the runtime's identity is required, and workers' access to the runtime's credentials is a mandatory Stage C gate.
- ADR-48: addendum, the worker daemon has no network.
- SEC-06 (new): the Backbone boundary does not authorise routes per workload (Backbone ac11465). The Stage B mitigation is a non-routable connectivity identity for the runtime. Per-workload route authorisation is a Backbone dependency and a Stage C gate.
- SEC-05: the key's identity is now the Stage B connectivity identity. Condition 1 is assessed in the decision pack.
- Stage C prerequisites: #231 and worker credential isolation stay mandatory; SEC-06 is added.
- 2026-12-31, owner decisions recorded:
    - SEC-06 is a platform security issue and a mandatory Stage C prerequisite. Its scope includes event publication and job claims, which over mTLS get a fixed permission set. A per-workload authorisation design for the Backbone owners is in `docs/security-reviews/2026-12-31-sec-06-model-authorisation-design.md`.
    - SEC-07 (new): the Stage B egress restriction is not continuously fail-closed (a 25–40 ms restore window). An independent tc default-deny layer was investigated and rehearsed; it is proposed for ansible-infra-Crows-Nest#237. Docker recovery after `nft flush ruleset` stays operator-controlled.
    - SEC-05: the signer AppRole is bound to 192.168.45.53/32, the runtime host's address after its VLAN 45 move.
- 2027-01-01: `crowsnest-prod` moved to 192.168.45.36 (ansible-infra-Crows-Nest#246). ADR-47 and the Crow's Nest example configuration name the new address.
- ADR-49: status of the B3 and B4 conditions.
- 2027-01-01, final VLAN 45 configuration: crowsnest-prod 192.168.45.36, crowsnest-runtime 192.168.45.53, Penny 192.168.45.23. The infrastructure's activation checker now refuses a change to either host's address after P0 and any disagreement between crowsnest-prod's Backbone address settings (ansible-infra-Crows-Nest#237).
- SEC-07: implemented, pending acceptance. A second, independent default-deny layer (tc on the Stage B bridge), owned and restored by the egress guard, is in ansible-infra-Crows-Nest#237 (1ebba43). In the VM rehearsal, single-layer loss, `nft flush ruleset`, a firewalld reload and a reboot gave 0 forbidden connects. SEC-07 stays open until independent and owner acceptance; until then the egress restriction is not described as continuously fail-closed.

Stage B roadmap phase B2 (ADR-49). Production goes from Stage A to Stage B only when the infrastructure's promotion PR pins this release and is merged, with the platform owner's explicit approval. Admission stays closed: no agent, model, director or credential, and the intake refuses every task.

### Added
- **Backbone connectivity check** (`integration.backbone.connectivity`, ADR-49). A mutual-TLS handshake with the Backbone boundary every `probe_seconds`. It verifies the server against the configured CA and name, presents the client certificate, waits `settle_seconds` for a refusal, and closes. It **sends no request**.
    - The states are `connected`, `rejected`, `unreachable`, `misconfigured` and `unchecked`.
    - It is reported in `/ready` (`backbone`) and `/metrics` (`crowsnest_runtime_backbone_connectivity_state`), and logged on change, without paths or key material.
    - It **never gates readiness**: a Backbone outage does not make the container unhealthy.
    - TLS material is re-read on every check, so a certificate rotated by Vault Agent is picked up without a restart. The check refuses to be configured without https, a CA file and a client certificate.
- **`integration.backbone.publish`** (default `true`). `false` starts no publisher: no event, no trace. The Stage B production configuration uses it to configure the endpoint for the check alone.
- ADR-49, Stage B topology.

### Changed
- **Production configuration is Stage B** (`deploy/production/runtime.yaml`):
    - Backbone endpoint `https://backbone.crowsnest.local:8443` with mutual TLS from `/run/agent-runtime/secrets/backbone-{ca.pem,client.pem,client.key}`;
    - `publish: false`; connectivity every 60 s;
    - the intake listens on `127.0.0.1` (was `0.0.0.0` inside a network-less container);
    - everything else is as in Stage A: no agents, models, directors or credentials, `accept_tasks: false`, ceiling `read`.
- **Compose** (`deploy/compose.yaml`):
    - `network_mode: none` is replaced by one **external** network, `${RUNTIME_NETWORK}`, which the infrastructure creates and restricts;
    - `extra_hosts` pins `backbone.crowsnest.local` to `${BACKBONE_ADDRESS}`;
    - the Backbone TLS directory `${RUNTIME_SECRETS_DIR}` is mounted read-only at `/run/agent-runtime/secrets` with `create_host_path: false`;
    - `dns: ${RUNTIME_DNS}`, a sink address from the infrastructure. Without it, Docker's embedded resolver forwards names from the host, past the egress restriction (measured on the reference VM);
    - still no published ports; all hardening is unchanged.
- The connectivity check reports a peer that is not a TLS service (an SSH banner, plain HTTP) as `unreachable`, not `rejected`.
- `JsonHttpClient`'s TLS context is built by the shared `client_ssl_context`, with no change in behaviour.
- RUNBOOK: the worker daemon is checked through the infrastructure's `crowsnest-agent-runtime-user-systemctl` helper and `journalctl _UID=...`, not `systemctl --user -M`, which SELinux refuses on the production hosts (DEP-PR-07).
- Security register: the owner's decisions of 2026-12-30 on SEC-01, SEC-02 and SEC-03 (conditional acceptances for connectivity-only Stage B, and the SEC-03 clarification).

### Schema
No migration. Rolling back to Stage A means pinning 0.9.0 again (ADR-49).

### Images
Base image digests are unchanged from 0.9.0.

## [0.9.0] — 2026-12-15 — Worker daemon lifecycle, single-task concurrency, release integrity

Includes DEP-PR-05B (single-task concurrency) and DEP-PR-06 (worker daemon lifecycle, ADR-48). Production stays at Stage A: the intake is closed and nothing executes.

### Release integrity
- **One version everywhere.** `pyproject.toml`, `service.yaml`, the package's `__version__`, the compose image tag (`crowsnest-agent-runtime:0.9.0`), the production worker image (`crowsnest-runtime-worker:0.9.0`) and this changelog's top heading are all 0.9.0, and `tests/test_release.py` keeps them equal.
    - It corrects `8eb6183`. That shipped package and image version 0.8.0 under a changelog heading of 0.8.1, and `__version__` 0.1.0.
- **Base images pinned by digest** (multi-arch index) in `docker/runtime.Dockerfile` and `docker/worker.Dockerfile`, enforced by the same test. A rebuild of a release uses the same bases.
- **The production worker image is versioned,** never `:latest`.
- **Immutable release tags.** `v<version>` is an annotated tag on the merge commit, created by a person and never moved or reused. Infrastructure pins the commit SHA and checks that the tag resolves to it (docs/RELEASE.md).
### Fixed
- **Stale socket after a rootless daemon restart** (acceptance of `8eb6183`, finding 1). `deploy/compose.yaml` now mounts the daemon's socket *directory*, `RUNTIME_DOCKER_SOCKET_DIR`, read-only at `/run/crowsnest-docker`, instead of the socket file. A restarted daemon's new socket is seen without recreating the container.
- **Root-owned directory at the socket path** (finding 2). The mount uses the long syntax with `bind.create_host_path: false`. A missing directory stops the container from starting instead of being created as root.
- **`/ready` ignored execution** (finding 3). Readiness now requires a reachable worker daemon with the bound engine id and the declared mode.
### Added
- **Execution health.**
    - A background probe (`execution.readiness.probe_seconds`, default 5; `max_age_seconds`, default 30) drives `/ready`, worker claiming and intake admission.
    - `/ready` returns the execution state (`ready`, `unavailable`, `mismatch`, `unchecked`), daemon id, mode and detail.
    - `status` reports `execution` and exits 1 when it is not ready.
    - New metrics: `execution_state{state}` and `attempts_deferred_total`.
- **Intake refuses new tasks while execution is unavailable,** with reason `execution_unavailable: ...` (after the `accept_tasks` check).
- **Deferred attempts.** Daemon unreachable, daemon mismatch, or a worker found gone before a command is sent: the attempt returns to the queue under its lease and resumes from its checkpoint when execution is back (`TaskStore.defer`). Internal event `attempt.deferred`. The attempt is not counted when a fresh probe confirms the outage. With the daemon healthy it counts, and at `max_attempts` the task pauses as `execution_unavailable_repeatedly`.
- **Interrupted commands are unknown outcomes.** A non-zero exit with the worker container gone, stopped or restarted is `WorkerInterrupted`: the action is `UNKNOWN` and the task pauses for a human (`uncertain_side_effect`). It is never re-run. An interrupted check defers instead.
- `tools/daemon_lifecycle_check.py`: real-daemon check of crash, restart, replacement, missing socket directory and reboot ordering, using the real compose file.
- Tests: `tests/test_daemon_lifecycle.py` (30 tests), and three real-daemon worker lifecycle tests in the Docker suite.
### Changed
- Failures are classified by the runtime's own `docker inspect` of the worker, never by command output, which the agent controls.
- Stage A compose sets `network_mode: none`.
- **Deployment interface:** `RUNTIME_DOCKER_SOCKET` is replaced by `RUNTIME_DOCKER_SOCKET_DIR`. The rootless daemon must listen on `docker.sock` in that directory (infrastructure DEP-PR-06B).
### Security
- SEC-03 reworded: the engine id is identification, not cryptographic authentication. Protection against a malicious daemon rests on the socket directory's ownership and mode.

### Changed: single-task concurrency for the dedicated runtime host (DEP-PR-05B)
- **Production runs at most one task at a time.** `deploy/production/runtime.yaml` sets `service.max_concurrent: 1` and `reserved_for_directors: 0`, and `deploy/compose.yaml` starts one worker (`--workers 1`). This matches the dedicated 2 vCPU / 4 GiB runtime host (infrastructure DEP-PR-01B), whose deployment refuses any release that accepts tasks with more. Stage A is unchanged: intake stays closed, so nothing executes.
- Not yet deployed: production stays pinned to `8eb6183` until 0.9.0 is approved, tagged, independently accepted and certified.

## [0.8.1] — Shipped as `8eb6183` (2026-12-05) with version metadata 0.8.0; corrected in 0.9.0 — Production deployment (DEP-PR-05, ADR-47)
### Fixed
- **Workers on a rootless Docker daemon could not write their workspaces.** They ran as the runtime's uid, which a rootless daemon maps to a subordinate uid. ADR-42's supported pilot daemon had never been tested; 7 of 15 Docker tests failed on it.
### Added
- **`execution.daemon: rootful | rootless`.**
    - The runtime verifies the declared daemon with `docker info` before the first worker, and refuses to run if it differs.
    - On a rootless daemon, workers run as container root, which is the runtime's own unprivileged host user. All other hardening is unchanged.
    - `WorkerSpec` refuses root except on a verified rootless daemon.
- **`integration.intake.accept_tasks`.** Set it to `false` to install without activating: every new task is refused before queueing, while health, readiness and metrics stay up. `validate` reports it as a note.
- **`deploy/production/runtime.yaml`:** the Stage A production configuration. It has no agents, models, credentials, Backbone publisher or capabilities, the policy ceiling is `read`, and the intake is closed.
- **Tests.**
    - `tests/test_deployment.py` checks the Stage A configuration and the compose file.
    - New unit tests cover daemon verification.
    - The Docker suite runs on either daemon, with new tests for worker file ownership and a misdeclared daemon.
### Changed
- **`deploy/compose.yaml` is now the production compose file** for `ansible-infra-Crows-Nest`:
    - it builds from the checkout;
    - it mounts only the runtime user's rootless socket (`RUNTIME_DOCKER_SOCKET`);
    - it keeps state at `/var/lib/crowsnest/services/agent-runtime/var`, the same path inside and out;
    - its configuration comes from the release, read-only;
    - it publishes no ports and joins no shared network;
    - it runs with `label=disable` (ADR-47).

  `RUNTIME_INTAKE_BIND` and the `XDG_RUNTIME_DIR` socket path are gone. The image version now matches the package (0.8.0).
- `DockerBackend.is_rootless()` treats an unreachable daemon as an error, never as a rootful daemon.
### Security (DEP-PR-05 review)
- **Daemon verification before every worker, bound to the daemon's identity.** The worker daemon is checked immediately before each agent and check worker is created, never once per process. The runtime binds to the first verified daemon's engine id (`DockerBackend.daemon_identity()`). A replaced daemon, a redirected socket or an unavailable daemon starts no worker. Regression tests cover these cases with a fake backend, the Docker CLI backend, and real daemons (`CROWSNEST_DOCKER_ALT_HOST`).
- **Isolation tests.** New Docker tests check that the kernel applies CPU, memory and pids limits (cgroup files, CPU throttling, OOM kill), and that workers see no host paths or devices, cannot mount, and run with no new privileges and seccomp. They pass on both daemons.
- **`docs/SECURITY-REGISTER.md`** records the approved exceptions: SEC-01 (`label=disable`), SEC-02 (container root on the rootless daemon) and SEC-03 (the residual window before `docker run`).

## [0.8.0] — Untagged (merged before 0.8.1) — Phase 4.1: runtime-verified results; Phase 4.2–4.4: validation integrity
### Added
- **File deliverables.** `kind: artifact` (with `media_type`) and `kind: structured`. The runtime reads the file itself, rejects links, paths outside `/out`, non-regular, empty, oversized, non-UTF-8 and invalid JSON/CSV files, applies the schema to the content, and keeps an integrity-hashed copy. `Result.artifacts` is the manifest.
- **Canonical structured results.** A structured deliverable is the content of the JSON file the agent's code wrote.
- **Registered checks.** Configured under `checks:` and pinned by SHA-256 of their code directory (`crowsnest-runtime checks list|digest`). They run in a fresh, network-less, read-only worker over JSON protocol v1, and fail closed.
- **Mandatory validation by policy.** `checks` on risk classes, and `validation.agents.<agent>` with `checks` and `independent_review`.
- **Validation evidence.** `Result.validation_evidence` and evidence in `validation.*` events, kept across correction cycles and checkpoints. The artifact manifest goes in `task.completed`.
- **Evaluation environment cases.** `environment.shared` runs a case in a real worker on fixture data, under the full pipeline. Fixture contents count towards the suite digest. Reports record validation cycles, deficiencies and checks passed.
- **Reconciliation example.** A reference reconciliation check, a variant evaluation dataset, a reviewer definition and suite, and the financial risk class.
- **Regression tests.** `tests/test_result_integrity.py` covers every Phase 4 acceptance failure. Docker tests cover check isolation.
- ADR-43.
### Changed
- The live reconciliation task returns its summary and report as verified files, under the `financial` risk class.
- The independent reviewer receives canonical deliverables, the text of artifacts and the checks already passed.
- Evaluations apply operator policy except model review. Mock-only cases also skip policy-required checks.
- `deterministic_checks: false` never disables structural checks (it never did; now documented).
### Added (Phase 4.2, ADR-44)
- **Operator-bounded check parameters.** `checks[].params` declares each parameter a task may pass: `type`, `required`, `default`, `fixed`, `enum`, `pattern`, `max_length`, `minimum`, `maximum`. Parameters are enforced at admission and closed by default. A task can tighten a bound, never loosen it. Violations reject the task with `invalid_check_params`.
- **Regression tests** for P4.1-01 and P4.1-02 in `tests/test_validation_integrity.py`.
### Changed (Phase 4.2)
- **Reference check: report figures are bound and signed (P4.1-01).** Each total is checked wherever it is stated with its label. Table amounts are read by column header for their own invoice. Signs, accounting negatives and shortfall/surplus words are enforced.
- **Reference check: exact cents, no tolerance (P4.1-02).** It no longer accepts a `tolerance` parameter, and it refuses any parameter it does not know, failing closed. Re-pinned.
- A policy-required check whose required parameters are missing is refused at admission (`invalid_check_params`) instead of failing validation afterwards.
### Added (Phase 4.4, ADR-46: authoritative source integrity)
- **Authoritative inputs.** A check parameter can be declared `input: {max_bytes}`, with the value `<workspace>/<path>`; it must be required, fixed or defaulted. At admission its workspace must be granted read-only; a write grant, or no grant, rejects the task with `protected_input_conflict`.
- **Input evidence.** Captured while provisioning, before the agent's worker starts:
  - read without following links; regular files only;
  - unchanged during the read, or retried, then refused;
  - copied, never linked, and published atomically to `inputs/<task_id>/` with a canonical manifest.

  Limits are configured in `execution.input_evidence` (`max_file_bytes`, `max_total_bytes`, `max_files`). The following fail the task with `input_unavailable` before the agent runs: another grant reaching the source, an unsafe or oversized source, or an environment without input support.
- **One snapshot for agent and checks.** The agent sees the snapshot read-only at `/inputs` and in place of the live workspace at `/shared/<workspace>`. Checks with inputs see `/inputs` and no `/shared`. Snapshots are re-verified before every validation.
- **Durable binding.** The evidence is written into the task's checkpoints the moment it is captured. Correction cycles, pause and resume, crash and lease recovery re-verify it and never capture again. A missing, altered or substituted snapshot fails closed.
- **Verdicts bound to the evidence.** The check protocol carries `input_evidence {snapshot_id, manifest_sha256}`. A pass counts only if `checked` confirms every input with its hash.
- **Provenance.** `Result.input_evidence` holds the snapshot id, manifest hash, capture time, and each file's workspace, path, hash and size. It is also recorded in checkpoints, in validation records (`input_snapshot_id`, `input_manifest_sha256`), in the `inputs.captured` / `inputs.verified` events and in the `task.completed` payload.
- **Retention.** `prune` removes the snapshots and abandoned staging directories of finished tasks under `outputs_days`.
- **Regression tests.** `tests/test_source_integrity.py` covers the VAL-26 matrix, including the corrected mutation fixture. Real-container tests in `tests/test_docker_integration.py` cover the agent's overwrite, append, delete and rename attempts, and an external source change after capture.
### Changed (Phase 4.4)
- **Reference check.** It reads `invoices` and `payments` only from hash-verified snapshots and reports them in `checked`. The shipped configuration declares both as inputs (10 MB each). Re-pinned.
- **Protected workspaces.** An agent sees only the declared inputs of a protected workspace, not its other files.

### Added (Phase 4.3, ADR-45: mandatory validation coverage)
- **Deliverable-bound check parameters.** A parameter rule can declare `deliverable: {kinds, media_types}`. At admission, the deliverable it names must be declared, required and of an accepted kind. Otherwise the task is rejected with `insufficient_validation_coverage`, so mandatory deliverables cannot be removed, made optional or downgraded to unverified values.
- **Coverage in check verdicts.** The protocol v1 verdict gains an optional `checked` list (`deliverable`, `sha256`). A pass from a check with deliverable-bound parameters counts only if it confirms every such deliverable, with the hash of the runtime's evidence copy. Otherwise validation fails closed.
- **Audit evidence.** Each check outcome records its effective `params` and its `covered` deliverables with hashes, in results, checkpoints and validation events.
- **Regression tests.** `tests/test_validation_coverage.py` covers the 22-row VAL-18 checklist. A real-worker test in `tests/test_docker_integration.py` checks coverage with the report parameter omitted.
### Fixed (Phase 4.3)
- **Report validation could be dropped (P4.2-01).** The reference check's `summary` and `report` parameters are fixed by the operator and bound to a structured and a Markdown artifact deliverable. A task chooses only its source data.
- **Reference check hardening.** It requires `report` unless `scope: summary_only` is fixed in a separately registered profile. It reads only hashed evidence copies, verifying each hash and that the summary value is its file's content, and reports what it examined. Re-pinned.
### Fixed
- **`status --json` exit code (P6-01).** It exited 0 when attention was needed (expired leases, uncertain actions or publish failures). Both output formats now return the same exit code: 1 when attention is needed.
### Schema
- No database migrations. Result, checkpoint, validation record and evaluation report models gain optional fields. The `task.completed` payload gains an optional `input_evidence`.

## [0.7.0] — 2026-12-03 — Phase 6: pilot hardening
### Added
- **Observability.** `/metrics` (Prometheus text) on the intake listener: task states, queue age, expired leases, pending approvals and questions, uncertain actions, Backbone publish lag and refusals, deliveries, and attempt counters and durations. Also `status [--json]` (exits 1 when attention is needed) and `serve --log-format json`.
- **Retention.** `retention:` windows and the `prune [--apply]` command, for finished tasks only. Events not yet offered to Backbone are kept.
- **Backups.** The `backup FILE` command makes a consistent online copy, checks its integrity and sets mode 0600.
- **Packaging.** Non-root runtime image (`docker/runtime.Dockerfile`, `make runtime-image`), `deploy/compose.yaml` (hardened, rootless Docker) and `deploy/systemd/agent-runtime.service`.
- **Load profile.** `tools/load_profile.py` (`make load-profile`).
- **Adversarial tests.** `tests/test_adversarial.py`.
- **Docs.** `RUNBOOK.md`, `RELEASE.md`, `SLO.md`, `PILOT-READINESS.md` and ADR-42.
### Changed
- A release refuses to run on a database migrated by a newer release (`SchemaTooNew`).
- Duplicate deliveries report the task they refer to.
- `serve` warns when `--workers` exceeds `service.max_concurrent`.
- Health and metrics probes log at debug level.
### Fixed
- Bursts of deliveries no longer wait about 1 s for a TCP retransmit (intake listen backlog 5 → 128).
- Deeply nested JSON deliveries get a final 400. Previously the connection dropped and Backbone would redeliver forever.
- A client that stalls mid-body can no longer hold an intake thread (`intake.read_timeout_seconds`, default 15).
### Schema
- No new migrations.

## [0.6.0] — 2026-12-03 — Phase 5: Crows Nest integration (released with 0.7.0)
### Added
- `crowsnest-runtime serve`: Backbone delivery intake, execution workers and Backbone publishing in one process, with graceful shutdown.
- Backbone delivery intake (`agent-runtime.task.requested`, `task.control-requested`, `human-input.provided`, optional `approval.decided`) with director scoping, at-least-once dedupe, idempotent task submission and `request.rejected` reports.
- Backbone publisher: milestone, result and escalation envelopes and per-attempt trace records from a durable journal cursor. Refused events are recorded (`publish`).
- `human.request` tool and `questions` / `answer` commands: agents can ask the requesting person; the task waits durably.
- Crows Nest service capabilities as gated tools, with Broker authorisation, trace propagation and escalation of unclear non-idempotent outcomes (e.g. `librarian.retrieve`, `librarian.proposal.create`).
- Vault-rendered secret files (`credentials: {id: {file: path}}`) and mTLS client certificates for service endpoints.
- `service.yaml`, `service-contract-tests.json`, generated event fixtures, `AGENTS.md` and `make certify` (Backbone `tools/test-service`).
- Example `examples/crowsnest/runtime.yaml`. ADR-41.
### Changed
- Terminal task events carry their outcome (deliverables or the failure report with pending approvals and questions) and the attempt id.

## [0.5.0] — Unreleased — Phase 4: validation and governance
### Added
- Independent review: `Validator` port and `AgentReviewer`, which runs a validator-role definition as an isolated child task with no tools and a strict verdict schema. Review failures fail closed (`validation_unavailable`, `validator_unavailable`).
- Review deficiencies feed bounded correction cycles, sent as untrusted data.
- `output_schema` on deliverables: a strict JSON Schema subset, checked deterministically.
- Risk classes (`policy.risk_classes`) and a global `policy.approval_at`. Calls at or above the effective threshold pause for human approval of their exact arguments. Commands: `approvals`, `approve`, `deny`.
- Evaluation suites (YAML, mock tools, a mandatory security case), `run_suite` and digest-bound `EvaluationReport`s.
- Durable definition registry (`registry.source: store`): propose → evaluate → approve → activate, plus reject, retire and history. `definitions` CLI group.
- `registry.propose_definition` tool: agents can propose drafts, never activate them.
- `validation.validator` setting; `validate` checks it.
- ADR-39, ADR-40.
### Changed
- File-mode activation blocks need `evaluation_report` (a passing report for exactly that definition) instead of `evaluation_evidence`.
- Shipped example agents are now drafts until evaluated and signed off.
- Approval is no longer a blanket denial: EXECUTE calls now pause for approval by default.
- Only people may resolve uncertain actions (a note is required).
- Event redaction also covers session ids, cookies and private keys, without hiding words like "passed".

## [0.4.0] — Unreleased — Phase 3: durable execution and scheduling
### Added
- `Journal` port in the core loop: intent before every tool call, outcome after, checkpoints at step boundaries, director controls read between steps.
- Resume from the last checkpoint with action reconciliation: idempotent retries with the same key, provider reconciliation, otherwise escalation.
- `TaskStore` interface and `SQLiteTaskStore` (migrations, WAL, fenced leases, event journal), with a conformance suite for a future PostgreSQL store.
- `ExecutionService`: priority queue, director capacity reservation, lease heartbeat, lapsed-lease recovery, pause, cancel (graceful or immediate), resume with budget extensions, uncertain-action resolution, write-conflict escalation.
- New attempts remove worker containers left by a crashed attempt of the same task.
- CLI: `submit`, `work`, `tasks`, `pause`, `cancel`, `resume`, `resolve`, `priority`; `show` reads the store.
- `service:` section in `runtime.yaml`.
- ADR-38.
### Changed
- Checkpoints carry the transcript, usage, findings and loaded skills instead of remaining-budget fields.
- Cancelled results now require a failure report.

## [0.3.0] — Unreleased — Real LLM integration (standalone increment)
### Added
- `OpenAICompatibleModelAdapter`: chat-completions adapter with a strict JSON reply protocol for `plan`, `tool_call`, `load_skill` and `final`; one bounded format-repair retry; typed errors for connection failures, timeouts, HTTP errors, malformed or truncated replies and identity mismatches.
- Model pinning with upstream identity checks; provider-reported token usage (or explicitly estimated usage) on every `model.responded` event.
- Operator-only endpoints from YAML (`models:`); redirects never followed; reserved request fields protected; optional bearer token from the credential broker, scrubbed from errors.
- Standalone CLI: `crowsnest-runtime agents | validate [--check-models] | run | show`.
- `terminal.python` tool (code on stdin) and host-side `workspace.list`, `workspace.read`, `output.write` tools confined to the task's mounts.
- No-progress guard: identical failing tool calls warn, then pause with `no_progress`.
- Live reconciliation example (`examples/live-reconciliation/`, synthetic data) and opt-in live acceptance test.
- ADR-37.
### Fixed
- Failed tool calls now return their diagnostic output (e.g. stderr) to the agent as untrusted data.
- Event redaction no longer hides token counters such as `prompt_tokens` or `tokens`.
### Verified
- Live acceptance passed with Qwen3-8B in thinking mode via the LLM Gateway (1 of 3 runs; the failures were caught by the independent check). See ADR-37.

## [0.2.0] — Unreleased — Phase 2 secure execution
### Added
- Isolated per-task Docker workers (ADR-36): non-root, read-only root filesystem, all capabilities dropped, `no-new-privileges`, no network, CPU/memory/PID limits, SELinux-aware mounts. Hardening is fixed in code.
- Mount and worker-spec validation that refuses container runtime sockets, system paths, root users and credential-like environment variables.
- Private task workspaces (scratch deleted, `/out` retained) and shared workspaces by explicit read/write grant; write grants need a MODIFY ceiling.
- Dedicated terminal tool (`terminal.exec`) running inside the worker, with timeouts and output limits.
- Worker always destroyed on every exit path; `environment.ready` / `environment.released` events.
- Credential broker interface; secrets leased per call to tool adapters only and scrubbed from outputs and errors. Static and environment-variable brokers.
- Skills: discovery, on-demand loading, speciality restriction; loading never grants permissions.
- YAML: `execution`, `credentials` (environment-variable names only) and `skills_dir` sections; example skill; worker Dockerfile; Makefile.
- ADR-36 (container backend).

## [0.1.0] — Unreleased — Phase 1 standalone vertical slice
### Added
- Python package `crowsnest_runtime` with versioned task, result, event and checkpoint contracts.
- Universal execution loop (receive, context, plan, act, evaluate, check, return) with bounded self-correction.
- Agent registry with draft/approved/active/retired lifecycle; activation requires evaluation and human approval.
- Policy gate enforcing scope outside the model: global → definition → task narrowing, side-effect ceilings, argument checks, fail-closed approval.
- Action ledger with intent recorded before invocation, idempotency keys, and pause-and-escalate on uncertain side effects.
- Fixed-model router, scripted fake model, local tool catalogue, in-memory and JSONL event sinks, secret redaction.
- Strict YAML configuration: `config/runtime.yaml`, `config/agents/*.yaml`, example task in `examples/tasks/`.
- ADR-35 (language, packaging, configuration format).

## [Unreleased] — 2026-12-02
### Added
- Initial product requirements, architecture, phased build scope and 34 draft architecture decisions.
- Explicit initial autonomy restrictions, recovery and validation requirements, and Engineering exclusion.

### Changed
- Added standalone system orientation, glossary, example assignment and explicit distinction between intended roles and verified deployment status.
- Expanded core documents and linked individual ADRs to the orientation. No architectural decisions changed.
