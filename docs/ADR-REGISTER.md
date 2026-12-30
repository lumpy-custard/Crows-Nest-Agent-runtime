# Architecture decision register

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



Date: 2026-12-02. All entries reflect the design conversation; formal repository acceptance and numbering remain pending. Each numbered entry is a draft ADR, with context, decision and consequence. Numbers are provisional and local to this package.

| ADR | Context / question | Agreed decision | Consequence / trade-off |
|---|---|---|---|
| 01 | Separate or shared engines | Universal core for directors and specialists | Shared maintenance; role separation by policy. |
| 02 | Execution placement | Independent specialist execution service | Director restart must not terminate delegated tasks. |
| 03 | Recursive delegation | Director-only initially; configurable recursion later | Limits fan-out; future depth and budget controls needed. |
| 04 | Agent definitions | Permanent specialists and temporary instances; Penny may propose specialists | Registry and dynamic assembly both required. |
| 05 | Definition governance | Human approval for permanent creation, modification and activation | Versioning and approval workflow required. |
| 06 | Model selection | Fixed approved model initially; future configurable selection by policy/directors | Provider-neutral interface; no initial model switching authority. |
| 07 | Memory | Central Brain via Librarian; task-local context; memory proposals | Avoid fragmented knowledge; controlled promotion and retrieval. |
| 08 | Validation | Risk-based checks and independent always-available validator | Direct bounded corrections through Backbone; high-risk human approval. |
| 09 | Failure handling | Configurable limits; checkpoint, pause and escalate with failure report | Avoid runaway workloads; resume authority needed. |
| 10 | Compute scheduling | Dynamic priority queue and protected director responsiveness | Resource contention management required. |
| 11 | Tools | Dynamic discovery initially unrestricted; speciality restrictions configurable; usage independently authorised | Discovery never grants execution rights. |
| 12 | Skills | Same discovery model as tools; load on demand; versioned | No permission expansion by skill loading. |
| 13 | Planning | Adaptive structured planning; mandatory where configured | Plans and revisions visible via events. |
| 14 | Recovery | Durable checkpointing and safe resume | Prevent repeated side effects; external persistence. |
| 15 | Human interface | Penny and Ava exclusively human-facing | Clarification/approval routed through directors. |
| 16 | Workspaces | Private and authorised shared workspaces; dedicated terminal | Isolation with controlled collaboration. |
| 17 | Execution isolation | Short-lived isolated containers/workspaces | Destroy after task; durable external artefacts/checkpoints. |
| 18 | Side effects | Configurable read/prepare/modify/execute and approval gates | Enforcement outside model and at service boundary. |
| 19 | Portability | Standalone dependency-independent core; interchangeable adapters | More interface design; no hard Backbone dependency. |
| 20 | Observability | Comprehensive structured logging; configurable detail, redaction and retention | Auditability with storage/privacy overhead. |
| 21 | Execution loop | One standard core loop; configurable specialist stages | Predictable lifecycle without specialist engine forks. |
| 22 | Context | Automatic compaction and external history | Preserve constraints and retrieve evidence as required. |
| 23 | Invocation | Director-only initially; event and scheduled interfaces later enabled by configuration | Proactive execution disabled at launch. |
| 24 | Contracts | Mandatory structured task and result schemas | Machine-readable coordination and acceptance. |
| 25 | Trust | Mandatory trust boundaries; external content untrusted | Policy cannot be overridden by content or agent. |
| 26 | Lifecycle | Persistent identity, on-demand default, configurable always-on availability | Registered specialists need not occupy compute. |
| 27 | Concurrency | Parallel reads; version checks/locks for writes; safe retry/escalation | Services retain integrity responsibility. |
| 28 | Extensibility | Stable core with modular runtime extension interfaces | Agents cannot install infrastructure extensions. |
| 29 | Configuration | Hierarchical, versioned inheritance; lower levels cannot override mandatory rules | Record effective policy; existing Engineering excluded. |
| 30 | Evaluation | Mandatory evaluations before permanent activation plus human approval | Regression and security checks required. |
| 31 | Credentials | Outside agent environment via API/MCP/directors and Vault | Agents receive capabilities, not persistent secrets. |
| 32 | Cancellation | Graceful default, immediate termination and supported rollback | No assumed reversibility; report completed effects. |
| 33 | Communication | Continuous audit, milestone notifications and immediate exceptions | Director context protected from routine noise. |
| 34 | Documentation | Mandatory ADRs for significant architecture; standard README/changelog | Maintain traceability and update docs with changes. |
| 35 | Implementation language, packaging and configuration format | Python 3.11+, pydantic contracts, strict YAML configuration (proposed) | Matches sibling services; human-readable config; interim YAML activation record until Phase 4. |
| 36 | Container backend | Docker behind an execution-backend interface; hardened workers; daemon access only in the execution service (proposed) | Consistent with existing infra; socket access is root-equivalent; rootless Docker in Phase 6. |
| 37 | Real LLM integration | OpenAI-compatible adapter with strict JSON reply protocol, pinned models, operator-only endpoints; standalone CLI (proposed) | Provider-neutral; invalid replies fail closed; task success now depends on model capability. |
| 38 | Durable store and execution service | Journal port in the core; one TaskStore interface (SQLite first, PostgreSQL via the same conformance suite); fenced leases, priority queue with director reservation (proposed) | Safe resume without repeated effects; single-host until PostgreSQL. |
| 39 | Validation and action approval | Deterministic and output-schema checks, independent validator child task, bounded correction, configurable risk classes, paused human approval of exact calls (proposed) | Failed validation fails closed; no gated effect before a person approves. |
| 40 | Definition governance | Content-digest-bound evaluation reports; files or durable store registry with propose → evaluate → approve → activate; agents may only propose (proposed) | Every activation backed by evidence for exactly that content. |
| 41 | Crows Nest integration | Runtime as a generic Backbone service: event delegation with director scoping and idempotent intake, milestone and trace publishing from a durable cursor, Broker-authorised capability tools, human requests, Vault-rendered credentials (proposed) | No changes to existing services; production needs governed grants; delivery authentication is a Backbone gap. |
| 42 | Pilot hardening | Content-free metrics and status, JSON logs, retention windows applied by `prune`, online backups with a newer-schema guard, non-root image with rootless Docker, load profile, adversarial boundary tests, release/rollback and SLOs (proposed) | Single-host pilot; pilot readiness, release procedure and SLOs need human sign-off. |
| 43 | Runtime-verified results | File deliverables read, format-checked, hashed and copied by the runtime; structured deliverables are the file's content; operator-registered, digest-pinned checks run isolated; policy-required checks and review per risk class and agent; validation evidence per cycle; evaluation cases in real workers (proposed) | Phase 4.1: remediates acceptance findings P4-01 to P4-04; domain rules stay outside the core. |
| 44 | Operator-bounded check parameters | Checks declare the parameters tasks may pass, with types, bounds, defaults and fixed values, enforced at admission and closed by default; the reference check compares exact cents and binds every report figure to its field with its sign (proposed) | Phase 4.2: remediates P4.1-01 and P4.1-02; a task can tighten a bound, never loosen it. |
| 45 | Mandatory validation coverage | Parameters that select what a check examines are operator-fixed and deliverable-bound: the named deliverables must be declared, required and verified files at admission; a pass must confirm, by evidence hash, every deliverable it covered; effective parameters and coverage are kept as evidence; reduced coverage only through a separately registered, policy-required profile (proposed) | Phase 4.3: remediates P4.2-01; requiring a check to run is not enough, it must cover what the operator mandates. |
| 46 | Authoritative source integrity | Operators declare authoritative check inputs, granted read-only with no other grant reaching them. Before the agent's worker starts, the runtime captures them atomically (no links, regular files, change-detecting, limited). It binds the evidence durably to the task, gives the agent and its checks the same read-only snapshot, and re-verifies it on every attempt and before every validation. Verdicts must confirm the input hashes, and the result records the input evidence (proposed). | Phase 4.4: remediates P4.3-01. Agents and validators operate on the same immutable source evidence. |
| 47 | Production deployment: rootless worker daemon, staged activation | `execution.daemon` declares the worker daemon and the runtime verifies it before any worker. On a verified rootless daemon, workers run as container root, mapped to the runtime's unprivileged user. The production compose file mounts only the rootless socket and keeps state at the same path inside and out. The daemon is re-verified before every worker and bound to its engine id. The Stage A configuration grants nothing and its intake refuses new tasks (`accept_tasks: false`) (accepted; exceptions SEC-01 and SEC-02). Amendment proposed in DEP-PR-01B: installed on the dedicated host `crowsnest-runtime`, one task at a time | DEP-PR-05: rootless workers could not write their workspaces; installation is kept separate from activation. |
| 48 | Worker daemon lifecycle and operational resilience | The rootless daemon's socket directory is mounted read-only, never the socket file, and never created by Docker (`create_host_path: false`). One execution probe drives `/ready`, claiming and intake admission (`execution_unavailable`). An infrastructure outage defers an attempt, under lease and without using an attempt, and work resumes automatically. A command whose worker died while it ran is an unknown outcome and is never repeated. Classification uses the runtime's own container inspection, never command output. Engine id is identification, not authentication (SEC-03) (proposed) | DEP-PR-06: remediates findings 1 to 3 of the `8eb6183` acceptance; recovery needs no root intervention. |
| 49 | Stage B topology: Backbone connectivity only | The runtime container joins one external network, restricted by the infrastructure to the Backbone boundary (TCP 8443, one address, name pinned with `extra_hosts`). No ports are published and the intake listens on loopback. Mutual TLS uses Vault-rendered files mounted read-only and referenced by path (no runtime credentials), re-read on every check. A handshake-only connectivity check sends no request, is reported in `/ready` and `/metrics`, and never gates readiness. `publish: false`. No inbound delivery. Rollback means pinning 0.9.0 (proposed) | Stage B roadmap B2 (S5, S6); owner decisions of 2026-12-28 to 2026-12-30. |
