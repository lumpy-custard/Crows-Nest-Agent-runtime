# ADR-40: Definition registry, evaluation and activation workflow

**Date:** 2026-12-03

**Status:** Proposed; replaces the interim YAML activation record of ADR-35 and implements the Phase 4 governance scope.

## Context
ADR-05 and ADR-30 require agent definitions to be versioned and evaluated, and changes to be approved by people before activation. Agents may propose definitions but never activate them. Phase 4's exit gate: definition changes require evaluation and approval. See [system context and glossary](../SYSTEM-CONTEXT.md).

## Decision
- **Content digest.** A definition's identity for governance is a canonical SHA-256 of its full content (`definition_digest`). Any edit changes the digest and invalidates earlier evidence.
- **Evaluation suites.** These are YAML cases: a task contract, mock tools with fixed responses, and expectations the runtime checks without a model.
  - Expectations cover status, failure reason, deliverable checks, tools called or not called, and tool-call and step limits.
  - A suite must contain at least one `security` case to pass.
  - `run_suite` runs only the candidate definition, against the configured model, with no workers and no real tools.
  - The `EvaluationReport` is bound to the definition digest and model. It cannot claim to pass when a case failed, and it records the provider-reported models.
- **Two activation sources**, chosen by `registry.source`:
  - `files` (default): an agent file runs only if its `activation` block names a person and points to a passing evaluation report for exactly that content.
  - `store`: the durable `SQLiteDefinitionRegistry`, which shares the task store's database and migrations. Its workflow is:
    1. propose (draft);
    2. evaluate (any number of times; the latest counts);
    3. approve (a person, with a note, and only on a passing report for the stored digest);
    4. activate (a person).
    A version can be rejected or retired at any point. Every step is appended to the definition's history. Definitions are immutable. `resolve_active` re-checks the stored content against its digest and refuses tampered rows.
- **Agent proposals.** The `registry.propose_definition` tool is a PREPARE action governed by the policy gate like any other. A proposal lands as a draft attributed to `agent:task:<id>`, and agent identities cannot approve, reject, activate or retire.
- **CLI.** The commands are `definitions list|show|evaluate|propose|approve|reject|activate|retire`, plus `approvals`, `approve` and `deny` for actions.

## Consequences
- Shipped example agents are drafts until someone evaluates them and signs them off.
- Evaluation with a real model is not deterministic. `repeat` runs a case several times and every run must pass.
- The quality of evidence depends on the suite. Approvers should read the report, not just its verdict.
