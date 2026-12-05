# Initial architecture — Generic Agent Runtime

Status: Proposed implementation design; architectural decisions in ADRs take precedence.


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


## Logical topology
```mermaid
flowchart TD
 H[Human] <--> D[Penny / Ava]
 D <--> B[Backbone adapter]
 B <--> S[Independent execution service]
 S --> Q[Priority scheduler]
 Q --> R[Universal runtime core]
 R --> X[Isolated short-lived worker container]
 R <--> P[Durable task and checkpoint store]
 R <--> A[Policy and capability adapters]
 A --> M[Model providers]
 A --> T[API / MCP tools and skills]
 A --> L[Librarian / Brain]
 A --> V[Credential broker / Vault]
 S <--> J[Independent validation role]
 J --> B
 R --> O[Redacted event and audit sink]
 O --> B
```
Directors use the same runtime core in their own availability arrangement; the independent execution service owns delegated task lifecycle. The diagram is logical, not a deployment mandate. Validator uses the same core and does not require a permanently occupied GPU. Corrections pass through Backbone and the task service rather than bypassing policy. Standalone adapters provide equivalent local contracts without Backbone.

## Proposed module boundaries
- `core`: agent loop, task contracts, result contracts, lifecycle and context management; no infrastructure imports.
- `policy`: effective configuration, scope checks, risk classification, approval and invocation gates.
- `registry`: versioned definitions, identity/address, evaluations and activation status.
- `scheduler`: priority, quotas, capacity reservation, leases and recovery.
- `execution`: container lifecycle, terminal, private/shared workspace grants and artefact export.
- `state`: task/event journal, checkpoints, action intents and results, durable references.
- `validation`: deterministic checks, review contracts, correction routing and approval gates.
- `adapters`: models, Backbone, API/MCP, skills, Librarian/Brain, Vault, storage, telemetry.
- `service`: task intake, status, cancellation, reprioritisation and event delivery.
- `evals`: mocked scenarios, regression and security tests.

## Proposed task lifecycle
```mermaid
stateDiagram-v2
 [*] --> Queued
 Queued --> Running
 Running --> Waiting: clarification or approval
 Waiting --> Queued: authorised response
 Running --> Paused: budget or preemption
 Paused --> Queued: authorised resume
 Running --> Validating: candidate result
 Validating --> Queued: bounded correction
 Validating --> Waiting: human approval required
 Validating --> Completed: checks satisfied
 Running --> Failed: unrecoverable failure
 Validating --> Failed: exhausted correction policy
 Running --> Cancelling
 Queued --> Cancelling
 Paused --> Cancelling
 Waiting --> Cancelling
 Validating --> Cancelling
 Cancelling --> Cancelled: termination confirmed
```
The state machine is illustrative: approval must resume the correct stage, not repeat completed work. Failures and pauses emit reports; cancellation is not final until termination and revocation are confirmed. Completed means all applicable validation and approval gates passed.

## Proposed versioned contracts
Task: schema_version, task_id, correlation_id, parent_task_id, director_id, agent_definition_version, objective, context_refs, deliverables, completion_criteria, capability_scope, risk_policy, priority, limits, validation_policy, effective_config_ref.
Result: task_id, attempt_id, status, deliverable_refs, findings, outstanding_issues, action_ledger_ref, resource_usage, validation_status, memory_proposals, failure_report (when relevant).
Event: event_id, schema_version, task_id, correlation_id, causation_id, actor_id, timestamp, event_type, redacted_payload or scoped reference.
Checkpoint: task_id, sequence, state, plan, context_refs, summary, action ledger position, remaining budget, validation state, workspace manifest, configuration version.

## Critical execution semantics (proposed)
Persist action intent before external invocation. Use stable idempotency keys for supported services; persist outcome and reconcile unknown outcomes before retrying. For non-idempotent actions without a reliable reconciliation interface, suspend and escalate rather than replay. Use leases/fencing for worker ownership, version checks for shared mutations, and durable event delivery with deduplication. Approval binds actor, action, resource, scope and expiry; material changes invalidate approval. Never infer approval from task text or validator feedback.

Containers are disposable; reconstruct from pinned image, durable checkpoints and authorised workspace artefacts. Arbitrary in-memory process state is not guaranteed recoverable; checkpoint at safe boundaries. Enforce filesystem/network/resource isolation and deny host socket/credential mounts. Use separate policy gates before consequential side effects; retrospective result review is insufficient for high-risk actions.

## Operations (ADR-42)
- `/metrics` (Prometheus text) and `status` report state from the durable store, so every process reports the same truth, plus per-process attempt counters. Metric labels are bounded identifiers, never task content, identities or secrets.
- Retention windows (`retention:`) are applied by `prune` to finished tasks only. Events not yet offered to Backbone are kept.
- `backup` makes consistent online copies. A release refuses a database migrated by a newer release, so rollback restores the pre-upgrade backup.
- Deployment: a non-root runtime image or a systemd unit; workers run on a rootless Docker daemon. See [RUNBOOK.md](RUNBOOK.md), [RELEASE.md](RELEASE.md) and [SLO.md](SLO.md).

## Crows Nest integration (ADR-41)
- The runtime is a generic Backbone service (`service.yaml`, `service/agent-runtime`). No Backbone code knows about it.
- Directors delegate by events (`agent-runtime.task.requested`, `task.control-requested`, `human-input.provided`). Backbone delivers them to the intake endpoint, which records each delivery once, maps the source service to a director, and lets directors act only on their own tasks.
- Milestones, results, escalations and questions are published to Backbone as canonical envelopes from a durable cursor over the runtime's journal, at least once and deduplicated by event id. Trace records follow each attempt.
- Crows Nest service capabilities (such as Librarian retrieval, or memory proposals staged in Librarian) are gated tools. Each call is Broker-authorised and invoked in the task's trace.
- Credentials come from Vault-rendered files or the environment. mTLS identity comes from configured certificate files.

## Validation and approvals (ADR-39, ADR-43, ADR-44, ADR-45, ADR-46)
- **Results are verified by the runtime, never taken on the model's word.** Each candidate passes, in order:
  1. Deliverable checks: presence, nothing undeclared, schemas.
  2. File checks. The runtime opens `artifact` and `structured` deliverables itself: no links, only inside `/out`, regular files only, within size, format-checked. It hashes each file and copies it out of the worker's reach. A structured deliverable is the file's content.
  3. Registered checks: operator code pinned by digest. Each runs in a fresh worker with no network, seeing only the evidence copies, the task's shared data and its own code.
- **Check parameters are bounded by the operator.** Each check declares the parameters a task may pass, with types, bounds and fixed values. Anything else rejects the task at admission. A task can select its inputs and tighten a bound, never loosen the standard (ADR-44).
- **Mandatory coverage.** Requiring a check to run is not enough: it must cover what the operator mandates. Parameters that select what a check examines are fixed and bound to deliverables. Those deliverables must be declared, required and verified files when the task is admitted. A pass counts only if the check confirms, by evidence hash, every deliverable it had to examine. Effective parameters and coverage are kept as evidence. Reduced coverage needs a separately registered profile required by policy (ADR-45).
- **Source integrity (ADR-46).** An agent and its validators work on the same immutable source evidence.
  - **Declaration and grants.** Operators declare a check's authoritative inputs, and their workspaces must be granted read-only, with no other grant reaching them.
  - **Capture.** While provisioning, before the agent's worker exists, the runtime captures them (no links, regular files, limited, unchanged while read). It copies them to a staging directory and publishes it atomically as `inputs/<task_id>/`, with a hashed manifest.
  - **Binding.** It binds the evidence durably to the task in its checkpoints.
  - **What workers see.** The agent sees the snapshot read-only at `/inputs` and in place of the live workspace. Checks with inputs see only `/inputs`, re-verified before every run, and must confirm the input hashes in their verdicts.
  - **Later attempts.** Correction cycles, resume and recovery re-verify the binding and never capture again.
  - **Trust boundary.** The source as it stood at task start is the trust boundary. Changes after that reach neither the agent nor the checks.
- **Required checks.** Risk classes and per-agent rules can require checks and review; tasks cannot remove them. A check that cannot give a verdict fails validation closed. Every pass is kept as validation evidence.
- **Independent review.** After those checks, independent review runs when the risk class asks for it. The reviewer is a validator-role agent run as a separate child task. It has no tools, sees the candidate as untrusted data, and answers in a strict verdict schema. If review is unavailable, the task fails.
- Deficiencies drive bounded correction cycles.
- Risk classes (operator config) set an approval threshold and whether review is required. A call at or above the effective threshold pauses the task until a person approves or denies those exact arguments. Approved calls are re-authorised and run without asking the model again.

## Definition governance (ADR-40)
- An evaluation report is bound to the definition's content digest and must include a passing security case.
- In `files` mode, an agent file runs only with a sign-off pointing to such a report.
- In `store` mode, a durable registry runs propose → evaluate → approve → activate, with history. Agents may propose drafts through a gated tool but never approve or activate.

## Durable execution (ADR-38)
- The core loop has no database code. It writes through a `Journal`: action intent before invocation, the outcome after, and a checkpoint at each step boundary. It reads director controls between steps.
- On resume, actions after the last checkpoint are reconciled, never blindly repeated. Uncertain outcomes wait for a person to record what really happened.
- The execution service owns task state in a `TaskStore` (SQLite now, PostgreSQL later through the same conformance suite). Workers claim tasks under fenced leases renewed by a heartbeat. A worker that lost its lease cannot write.
- Scheduling is by priority, then age, with slots reserved for directors. Pause, cancel (graceful or immediate), resume with extra budget and reprioritisation are director controls.
- A new attempt removes worker containers left by a crashed attempt of the same task.

## Model adapters (ADR-37)
Model access goes through the `ModelAdapter` port. The first real adapter speaks the OpenAI-compatible chat-completions API, so the Crows Nest LLM Gateway, a vLLM server or any compatible endpoint can be used without core changes.

- The model answers in a JSON reply protocol (`plan`, `tool_call`, `load_skill`, `final`). Replies are validated strictly per kind before the loop sees them; invalid replies fail the call after one bounded repair attempt, and the task fails closed. Valid tool calls still pass through the policy gate.
- Trusted instructions are sent as the system message; untrusted content is sent as delimited data blocks.
- Endpoints and parameters come only from operator configuration. Redirects are not followed and nothing in a reply can select an endpoint.
- Each agent is pinned to one `ModelRef`; the provider-reported model is checked against the expected upstream model.
- Provider token usage is recorded per call, or explicitly marked as estimated when missing.
- The adapter runs in the runtime process. Isolated workers have no network.

## Configuration hierarchy
Global mandatory policy → deployment/Crows Nest policy → speciality → approved definition → task. More specific layers may narrow rights or customise behaviour within authorised bounds. Snapshot effective configuration, record provenance, enforce current revocations and security policy during resumed work. Runtime extensions installed by authorised maintainers only.

## Security and data
Treat external content as data; validate tool arguments and authority independently of model output. Keep credentials in broker/adapters, not environment variables exposed to agents. Scope shared workspaces and artifact links; redact logs and protect raw sensitive records separately. Brain promotion is a proposal, not a direct agent write. Exact retention windows, credential broker interface, risk taxonomy and deployment topology remain open.
