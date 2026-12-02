# Generic Agent Runtime — Product Requirements Document

**Status:** Draft for review | **Date:** 2026-12-02 | **Product:** Crows Nest generic agent runtime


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


## Purpose
Provide one reusable, locally deployable agent execution engine for Penny, Ava and specialist agents. Keep directors responsive while delegated work runs independently, with recoverable state, controlled autonomy and auditable outcomes. The core must also operate outside Crows Nest through replaceable adapters.

## Users and roles
- Human operator: approves permanent agent definitions and consequential actions through Penny/Ava.
- Penny/Ava: exclusive human-facing directors; delegate structured tasks, reprioritise, resolve questions and escalations.
- Specialist: on-demand execution, private task context, scoped tools and skills, structured results.
- Validator: independent, always-available role; reviews results and routes bounded corrections directly through Backbone.

## Functional requirements
| ID | Requirement | Acceptance criterion |
|---|---|---|
| FR01 | Universal runtime and independent execution service | Same core runs director and specialist roles; restarting a director does not terminate delegated work. |
| FR02 | Agent registry and configuration | Register persistent identities/addresses, approved versioned definitions and temporary instances; record effective policy per task. Permanent changes require evaluation and human approval. |
| FR03 | Delegation and invocation | Only Penny/Ava initiate assignments initially; recursive delegation and event/scheduled triggers disabled but supported by policy interfaces. |
| FR04 | Model management | Provider-neutral adapter; fixed approved model per agent initially; later selection policy and director authority configurable. |
| FR05 | Task contracts | Require objective, context references, deliverables, success criteria, constraints, priority and validation; reject invalid contracts. |
| FR06 | Execution loop | Standard receive/context/plan/act/evaluate/check/return loop; adaptive planning with mandatory policy gates; specialist stages via configuration. |
| FR07 | Tools and skills | Dynamic discovery, initially unrestricted across registered catalogues; speciality restrictions configurable; discovery/loading never grants execution rights. |
| FR08 | Permissions and trust | Enforce scope and approval outside model; external content untrusted; read/prepare/modify/execute policies; no lower-level escalation. |
| FR09 | Workspace and terminal | Dedicated terminal and short-lived isolated container; private workspace plus scoped shared task workspace; no host credentials; authorised output and checkpoints external. |
| FR10 | Recovery | Resume durable checkpoints after process or host restart; preserve plan, context, tool ledger, validation and limits; do not blindly replay uncertain side effects. |
| FR11 | Scheduling and limits | Priority queue with dynamic director reprioritisation, reserved director capacity, per-task limits and pause/escalation with failure report. |
| FR12 | Context and memory | Automatically compact context; retain authoritative constraints and external history; retrieve knowledge through Librarian; propose durable memories to Brain via controlled write path. |
| FR13 | Validation | Risk-based automated checks, independent review, and human approval for high-risk actions; bounded correction cycles without director mediation. |
| FR14 | Human interaction | Route questions, approvals and escalations exclusively through Penny/Ava; checkpoint while awaiting response. |
| FR15 | Observability | Structured events and redacted terminal/tool activity, decisions, relationships, resource use and validation history; milestone notifications and on-demand inspection. |
| FR16 | Concurrency | Support parallel reads; service-enforced version checks/locks for writes; safe retries or escalation. |
| FR17 | Cancellation | Graceful default, immediate stop/revoke option, supported compensating actions only; report completed and uncertain effects. |
| FR18 | Extensibility | Stable core interfaces for scheduler, context, validation, models, execution environments and retrieval; infrastructure changes not agent-controlled. |
| FR19 | Secrets | API/MCP or authorised director-mediated access; Vault or equivalent handles credentials outside agent execution and context. |
| FR20 | Evaluation and documentation | Mock-tool evaluations and regressions gate permanent definitions; mandatory ADRs for significant architecture; update README and changelog. |

## Non-functional requirements
- Local-first; no specific model vendor, language, database or container engine mandated yet.
- Security boundaries cannot be disabled by agent configuration; least privilege, fail closed on missing authorisation, redaction and retention controls.
- Recoverability and side-effect integrity take precedence over throughput.
- Structured versioned contracts and adapter conformance tests; no Crows Nest import dependency in core.
- No client PII in Librarian; durable knowledge promotion subject to existing Brain policy; audit access scoped.
- Director responsiveness and resource consumption measurable; numeric SLOs to be agreed after profiling local hardware.

## Scope and release gates
Initial release: director-only invocation, fixed models, no recursive delegation, locally executed specialists, controlled tools/skills, durable recovery, validation, human-facing director routing and observability. Event/schedule invocation and dynamic model selection are designed for but disabled initially. Existing Engineering service, its agents, repositories, and deployment workflows are expressly excluded; no migration or integration.

Release acceptance: demonstrate standalone execution with fake adapters; Crows Nest adapter integration in a controlled environment; security and crash/replay tests; approval and cancellation tests; resource contention test; independent validation and correction test; human review of docs and evaluation results. No production write access before relevant service policy and integration tests pass.

## Success measures (proposed; thresholds pending)
Task completion and validation pass rates, correction frequency, recovery success, duplicate side-effect incidents (target zero in tests), escalation rate, queue latency, director response latency, and resource utilisation. Capture baseline before setting production thresholds.
