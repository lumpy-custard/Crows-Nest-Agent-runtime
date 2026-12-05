# Initial build scope and delivery plan

Status: Proposed sequencing; no implementation or repository changes authorised by this draft.

| Phase | Build scope | Exit gate |
|---|---|---|
| 0 — Contracts and boundaries | Confirm existing Backbone interfaces, local model adapter, deployment hardware, ADR numbering, policy/approval contract and repository conventions. Establish README, changelog, test harness. | Versioned schemas and adapter contracts reviewed; Engineering untouched. |
| 1 — Standalone vertical slice | Universal core, task/result schemas, registry, fixed-model adapter, local fake tools, standard loop, structured event sink. | A mock specialist completes a task independently with reproducible tests. |
| 2 — Secure execution | Policy inheritance, dynamic discovery, tool/skill scope, isolated workers and terminals, credential broker interface, scoped workspaces. | Denied calls never reach service; isolation, injection and credential leakage tests pass. |
| 3 — Durable execution and scheduling | Checkpoints, action ledger, recovery, queue priority, director resource reservation, budgets, pause/resume, failure reports, cancellation and conflicts. | Crash tests at tool boundaries; no duplicate effects in supported scenarios; uncertain outcomes escalate; priority contention tested. |
| 4 — Validation and governance | Validator role, deterministic tests, bounded correction routing, risk gates, human approvals, definition proposals, evaluation and activation workflow. | Failed validation cannot silently pass; no high-risk effects before approval; definition changes require evaluation and approval. |
| 5 — Crows Nest integration | Backbone task/event adapter, Penny/Ava delegation and human requests, Librarian/Brain retrieval and proposals, Vault-mediated API/MCP access. | Controlled end-to-end delegation, recovery, correction, escalation and cancellation; no changes to existing Engineering service. |
| 6 — Pilot hardening | Observability, retention/redaction, load profiling, operational runbooks, deployment packaging, regression and adversarial tests. | Human-reviewed pilot readiness; approved release and rollback procedure; target SLOs established. |


### Phase 4.4 status (authoritative source integrity)
Implemented (ADR-46) after the Phase 4.3 acceptance run showed that an agent with write access could change the source data its result was then validated against (P4.3-01; work packages VAL-20 to VAL-27). It shipped in two steps. PR #13 added protected inputs and check-side snapshots. The follow-up completes the specification: agents work on the snapshot, the evidence is bound durably to the task, capture is atomic and change-detecting, verdicts are bound to the input hashes, and the evidence appears in the result and the completion event.
- **Protected inputs:** operators declare authoritative inputs; their workspaces must be granted read-only, with no other grant reaching them.
- **Input evidence:** captured before the agent's worker starts and published atomically. Agent and checks see the same read-only snapshot. It is bound to the task in its checkpoints, re-verified on every attempt and before every validation, and never recaptured.
- **Regression tests:** `tests/test_source_integrity.py` covers the VAL-26 matrix. Real-container tests cover source protection. The 35 Phase 4.3 acceptance probes pass against the branch in real Docker.

### Phase 4.3 status (mandatory validation coverage)
Implemented (ADR-45) after the Phase 4.2 acceptance run found that a required check could pass without examining the report (P4.2-01; work packages VAL-15 to VAL-19).
- **Operator-fixed coverage:** parameters that select what a check examines are fixed and bound to deliverables, which must be declared, required and verified files at admission.
- **Confirmed coverage:** a pass must name every such deliverable with its evidence hash, or validation fails closed. Effective parameters and coverage are kept as evidence.
- **Authorised profiles:** reduced coverage, such as summary-only, needs its own registered check under its own policy.
- **Regression tests:** `tests/test_validation_coverage.py` covers the VAL-18 checklist.

### Phase 4.2 status (validation integrity)
Implemented (ADR-44) after the Phase 4.1 acceptance run found two financial integrity defects (P4.1-01, P4.1-02; work packages VAL-11 to VAL-14).
- **Report figures** are bound to their fields and checked with their sign.
- **Check parameters** are declared and bounded by the operator, and enforced at admission. The reference check compares exact cents and has no tolerance.
- **Regression tests:** `tests/test_validation_integrity.py`.
- **Separate work:** reviewer protocol and competency (REV-01 to REV-03) is assessed on its own. Deterministic report rendering from canonical results (ART-01) is a future enhancement.

### Phase 4.1 status (result integrity)
Implemented (ADR-43) after the Phase 4 acceptance run found that results were checked for shape, not truth (findings P4-01 to P4-04, work packages VAL-01 to VAL-10).
- **File deliverables** are read, checked, hashed and kept by the runtime. A structured deliverable is the file's content.
- **Checks** are operator-registered and digest-pinned, and run isolated. They can be required per risk class and per agent.
- **Evidence and evaluations:** validation evidence is kept per correction cycle, and evaluation cases can run in real workers.
- **Regression tests:** `tests/test_result_integrity.py` reproduces every observed failure. The reference reconciliation check is in `examples/live-reconciliation/checks/`.

### Phase 6 status
Implemented (ADR-42). The exit gate is a human review: [PILOT-READINESS.md](PILOT-READINESS.md) collects the evidence and the decisions for the platform owner.
- **Observability:** `/metrics`, `status`, JSON logs and an alert table in [RUNBOOK.md](RUNBOOK.md).
- **Retention:** `retention:` windows applied by `prune`. **Backups:** `backup`, plus a refusal to run on a newer schema.
- **Packaging:** non-root runtime image, hardened compose file, systemd unit and rootless Docker.
- **Load profiling:** `tools/load_profile.py`, baseline in [SLO.md](SLO.md). It found and fixed an intake backlog stall.
- **Adversarial tests:** `tests/test_adversarial.py`. These found and fixed poison bodies being redelivered forever and stalled clients holding threads.
- **Proposed for approval:** the release and rollback procedure ([RELEASE.md](RELEASE.md)) and the SLO targets ([SLO.md](SLO.md)).

### Phase 5 status
Implemented (ADR-41), without changes to existing services. Exit gate evidence:
- `tests/test_crowsnest_e2e.py` drives the runtime over HTTP exactly as Backbone delivers. It covers delegation with Librarian retrieval through the Broker, validation correction, escalation for approval, a question relayed by the director, cancellation and recovery after a worker dies. Every envelope and trace is validated against the real Backbone schemas.
- `tests/test_serve.py` runs the `serve` process from YAML with a Vault-style secret file.
- `make certify` passes Backbone's `tools/test-service`.
- Remaining: governed registration and grants, the Interface Agent client change, and authenticated Backbone delivery. See ADR-41.

### Phase 4 status
Implemented (ADR-39, ADR-40). Exit gate evidence:
- Failed validation cannot silently pass. Deterministic and schema checks run first, then independent review; unavailable or contradictory review fails closed; correction is bounded.
- No high-risk effect before approval. Gated calls pause with their exact arguments and need a person's decision, and approved calls are re-authorised and run without consulting the model. Tests cover crashes before and after approval, and agents trying to approve.
- Definition changes require evaluation and approval. Content-digest-bound reports and a mandatory security case are checked in both registry modes, tampered definitions are refused, and agents can only propose.

### Phase 3 status
Implemented (ADR-38): journal port, checkpoints and resume reconciliation in the core; SQLite task store behind a PostgreSQL-ready interface and conformance suite; execution service with fenced leases, heartbeat, lapsed-lease recovery, priority queue, director capacity reservation, pause/cancel/resume with budget extensions, uncertain-action resolution; CLI commands. Exit gate evidence: crash tests at every tool boundary and a real SIGKILL test; no duplicate effects for idempotent or reconcilable tools; uncertain outcomes escalate and block resume until resolved; priority and reservation contention tested.

### Standalone increment: real LLM integration (after Phase 2)
OpenAI-compatible model adapter, standalone CLI, `terminal.python`, workspace file tools and a no-progress loop guard (ADR-37). Independent of Phase 3. Exit gate: existing automated and Docker tests pass; adapter and CLI tests pass; invalid replies cannot bypass runtime controls; no credential exposure; no leftover workers; at least one genuine autonomous assignment completes with independently verified figures (see `tests/test_live_inference.py`).

## Background and system context
Crows Nest is a locally oriented, modular assistant and automation platform. Its intended purpose is to coordinate human requests and specialist services without requiring users to interact with each service separately. It uses an event-driven coordination layer. The generic agent runtime proposed here is a new reusable execution engine, not a replacement for the entire platform. It must work independently of Crows Nest as well as within it.

### Component glossary and boundaries
| Component | Role in the proposed system | Boundary |
|---|---|---|
| Penny | Human-facing director agent for the operator | Delegates, prioritises and handles approvals and escalations; does not execute all delegated work itself. |
| Ava | Human-facing director agent for staff | Same orchestration pattern, subject to its own permissions. |
| Backbone | Coordination layer for events, workers and traceability | Crows Nest integration adapter; not a dependency of the standalone core. |
| Generic runtime | Shared agent execution engine | Runs a standard lifecycle for directors, specialists and validation roles with different configurations. |
| Execution service | Independent host for delegated assignments | Owns task state, scheduling, recovery and worker lifecycle. |
| Specialist agent | Configured role with tools, skills and permissions | Runs on demand in isolated short-lived environments; no direct human contact. |
| Validation agent | Independent review role | Reviews results and routes corrections through Backbone, within existing scope and limits. |
| Librarian | Knowledge retrieval and context assembly service | Mediates retrieval; no client personally identifiable information in Librarian. |
| Brain | Durable institutional knowledge | Receives controlled memory proposals; not a private memory store for individual specialists. |
| Vault | Credential storage boundary | Credentials are handled by authorised adapters, not exposed to agents. |
| MCP | Model Context Protocol, an interface for discovering and invoking tools | Discovery does not imply authority to execute; API integrations may also be used. |
| Engineering | Separate existing Crows Nest service | Explicitly excluded from migration, modification and integration in this build. |

These descriptions express the intended architectural roles, not a verified inventory of deployed services. Existing interfaces, availability and permission contracts must be confirmed before integration. Local deployment is the initial assumption; exact hardware and model choices remain open.

### Example end-to-end assignment
A human asks Penny for a research summary. Penny submits a structured task contract through Backbone to the independent execution service. The scheduler assigns an isolated worker running the generic core. The worker discovers relevant authorised tools and skills, retrieves permitted context and records checkpoints and events. It produces a structured result; automated checks or independent review are applied according to risk. The validator can return deficiencies directly through the coordination layer for bounded corrections. Penny receives the completed result or a failure report and communicates with the human. Any durable knowledge is proposed through the controlled memory path, not written directly by the worker. The worker environment is destroyed after completion; authorised outputs and durable execution records remain according to retention policy.

### Terms used throughout
An **agent definition** is a versioned configuration, whereas an **instance** is a particular execution of that definition. A **skill** describes how to perform work; a **tool** provides an executable capability; a **runtime extension** changes the engine and is controlled by maintainers. A **checkpoint** is durable execution state, not a guarantee that an external action can be replayed safely. An **adapter** translates between the runtime's interfaces and a particular external service. An **ADR** (Architecture Decision Record) records a significant decision, its context and consequences; a **PRD** (Product Requirements Document) defines what the product must achieve. A release gate is a set of conditions that must be met before advancing or deploying.


## Initial pilot slice
Start with a read-only research or synthetic reconciliation assignment, using non-sensitive data and mock or scoped read-only tools. Demonstrate a temporary specialist and an approved permanent definition, forced restart, independent correction, priority change and human clarification. Only expand to real writes after service-specific authorisation and side-effect tests.

## Deferred / excluded
Existing Engineering service integration or modifications; autonomous recursive delegation; event/scheduled production invocation; dynamic director-driven model selection; uncontrolled permanent agent evolution; automatic Brain writes; production dashboards beyond initial inspection interface. Future capabilities must have explicit policy gates and tests before enablement.

## Open decisions before production
Language and packaging, durable store, queue implementation, container backend and host OS; current Backbone schemas and integration compatibility; local models and hardware budgets; risk classification and approval ownership; exact retention/redaction policies; tool idempotency support; Brain promotion workflow; quantitative performance thresholds. No effort estimates are asserted without repository and infrastructure inspection.

## Definition of done
Tests and evaluations passing; documented behaviour and failure modes; ADRs for significant changes; README and changelog updated; deployment/recovery instructions; no secrets in artefacts/logs; reviewed permission and approval boundaries; evidence attached to release review. No merge or deployment is implied by this plan.
