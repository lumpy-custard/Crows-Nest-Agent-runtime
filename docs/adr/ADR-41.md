# ADR-41: Crows Nest integration as a generic Backbone service

**Date:** 2026-12-03

**Status:** Proposed; implements the Phase 5 integration scope in BUILD-PLAN.md without changes to Backbone, Librarian, Brain, the Interface Agent, Quark, the LLM Gateway or the Engineering service.

## Context
Phase 5 connects the runtime to Crows Nest:
- Backbone task and event adapters;
- delegation and human requests from Penny and AVA;
- Librarian/Brain retrieval and proposals;
- Vault-mediated access.

Backbone requires services to plug in through declarations only (the generic service plugability invariant), with no service-specific Backbone code. Its existing job control plane (`/v1/agent-jobs`) is hard-wired to Penny and AVA workloads and carries free-text objectives, so the runtime cannot use it without a Backbone change. Brain has no write capability yet. Librarian already offers governed retrieval and `librarian.proposal.create` for staging agent knowledge proposals. ADR-19 requires the core to stay independent of Crows Nest. See [system context and glossary](../SYSTEM-CONTEXT.md).

## Decision
- **The runtime is an ordinary Crows Nest service**, `agent-runtime`.
  - `service.yaml` declares the events it consumes and emits, its network needs and its identity requirements (`service/agent-runtime`, enrollment and mTLS required).
  - `service-contract-tests.json` and generated fixtures pass Backbone's `tools/test-service` (`make certify`).
  - Registration, enrollment, event grants and Broker grants remain governed environment decisions.
- **Delegation by events.**
  - Directors publish `agent-runtime.task.requested`, carrying a full task contract. They also publish:
    - `task.control-requested` to pause, cancel, resume with extra budget, or reprioritise;
    - `human-input.provided` to answer a question;
    - optionally `approval.decided`.
  - Backbone delivers these to the runtime's intake endpoint.
  - Each source service maps to one director. A director can submit tasks only in its own name and can only control its own tasks; other tasks look unknown.
  - Deliveries are recorded by event id before they take effect, so repeats are answered from the record. Task submission is also idempotent by contract.
  - Rejections are final (HTTP 200) and reported as `agent-runtime.request.rejected`.
- **Results by events.** Directors receive only what they need (ADR-33):
  - task started, completed (with deliverables), failed, paused (with pending approvals and questions) and cancelled (with completed and uncertain effects);
  - rejections, approval requests and questions for people.
  These are published as canonical envelopes from a durable cursor over the runtime's event journal. Publishing is at-least-once, and Backbone deduplicates by event id. A trace record is published per finished attempt. The full audit stays in the runtime's journal.
- **Human requests.** The `human.request` tool records an agent's question durably and pauses the task. A person answers through the CLI, or the director relays the answer; the answer becomes the call's output as untrusted data. Answers inform the agent but authorise nothing.
- **Service capabilities as gated tools.** Operators declare which capabilities agents may be offered. Retrieval (for example `librarian.retrieve`) is READ; memory proposals through `librarian.proposal.create` are PREPARE, so they are subject to approval thresholds.
  - Each call is authorised by the Broker (`/v1/authorize`) and then invoked at `POST /v1/capabilities/{id}/invoke` in the task's trace.
  - A non-idempotent call with an unclear outcome escalates and is not retried.
  - Endpoints come only from configuration, and redirects are never followed.
- **Vault-mediated credentials.** Secrets come from files rendered by Vault Agent (refused if readable by other users, and re-read on each lease) or from the environment. mTLS client certificates are configured by file path. Secrets, client keys and Broker tokens never reach models, events or workers.
- **`crowsnest-runtime serve`** runs the intake endpoint, execution workers and the publisher in one process, and shuts down gracefully.

## Consequences
- **Backbone deliveries are not authenticated** (the delivery worker posts plain JSON), so anyone who can reach the intake endpoint can impersonate a director. Mitigations: intake binds to localhost by default and should be reachable only from the Backbone delivery network; contracts are capped by global policy and the policy gate; remote approvals are off by default; human approval of gated calls stays local. Closing the gap needs authenticated delivery from Backbone, which is a Backbone decision. Requested in [Crows-Nest-Backbone#123](https://github.com/lumpy-custard/Crows-Nest-Backbone/issues/123); accepted for the pilot with the network-placement mitigation.
- Penny and AVA need a small client change to publish `agent-runtime.*` requests and consume results. That change belongs to the Interface Agent repository.
- Brain proposals go through Librarian's governed staging until Brain exposes its own path.
- Production use waits on workload enrollment, event grants and Broker grants in the governed environment manifest.
