# ADR-39: Validation, risk classes and human approval of actions

**Date:** 2026-12-03

**Status:** Proposed; implements the Phase 4 validation and action-approval scope in BUILD-PLAN.md.

## Context
ADR-08 (validation), ADR-15 (human interface), ADR-18 (side effects) and ADR-30 require results to be checked before they are reported, a validator role independent of the worker, bounded correction, risk-based gates, and human approval before consequential effects. Phase 4's exit gate: failed validation cannot silently pass, and no high-risk effect happens before approval. See [system context and glossary](../SYSTEM-CONTEXT.md).

## Decision
- **Deterministic checks first.** Every deliverable is checked for presence. A deliverable may declare an `output_schema` (a strict, documented JSON Schema subset; unsupported keywords are rejected when the contract is created). Schema failures become deficiencies.
- **Independent review.** When the task's risk class (or the task) requires it, a `Validator` reviews the result after the deterministic checks pass. The default `AgentReviewer` runs a configured validator-role definition as a separate child task:
  - with no tools, a READ ceiling, its own `review` risk class and no further review;
  - the task brief is trusted context, while the candidate output is untrusted data;
  - it must answer in a strict verdict schema, and a passing verdict cannot carry deficiencies.
  If review is required but no validator is configured, the task is rejected at intake (`validator_unavailable`). If the reviewer cannot give a valid verdict, the task fails (`validation_unavailable`). It never passes by default.
- **Bounded correction.** Deterministic and review deficiencies go back to the worker as untrusted data under a trusted instruction. They share the task's `max_correction_cycles`. When the budget runs out the task fails with the deficiencies in its failure report.
- **Risk classes.** These are operator configuration (`policy.risk_classes`). Each class sets `approval_at` (a side-effect level, or none) and `independent_review`. The defaults are:
  - `low`: neither;
  - `medium`: review;
  - `high`: approval from MODIFY, plus review.
  An unknown class is rejected (`unknown_risk_class`).
- **Approvals.** The policy gate requires approval at the lowest of three thresholds: global `approval_at` (default EXECUTE), the risk class threshold, and PREPARE when the contract says `requires_human_approval`. The gate runs after all other checks, so a call that would be denied is never queued for approval.
  - A call needing approval is recorded `awaiting_approval` with its exact arguments, `approval.requested` is emitted, and the task pauses.
  - A person approves or denies it with a note (`approve` / `deny`). Identities prefixed `agent:`, `instance:` or `worker:` are refused.
  - Resume is blocked while any call is waiting.
  - On resume, an approved call is re-authorised against current policy and invoked with the stored arguments. The model is not asked again, so it cannot change an approved call. A denied call is reported back to the agent as denied.
  - Task text, tool output and validator feedback cannot grant approval.

## Consequences
- Tasks in reviewing risk classes cost an extra model call per review and need a validator definition deployed.
- Approval latency is human latency. Tasks wait paused, holding no worker.
- The schema subset is deliberately small. Richer checks belong in a validator or a dedicated tool.
- Approvals do not expire yet: an approved call runs on the next resume, after policy is re-checked. Expiry, and approval by a director over Backbone, come with Phase 5.
