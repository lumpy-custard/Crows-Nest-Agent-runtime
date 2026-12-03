# ADR-43: Runtime-verified results: file deliverables, registered checks, validation evidence

**Date:** 2026-12-03

**Status:** Proposed; Phase 4.1. Remediates the Phase 4 acceptance findings P4-01 to P4-04 without reopening ADR-39 or ADR-40.

## Context
The Phase 4 acceptance run showed that validation checked a result's *shape*, not whether it was *true*:
- **P4-01:** A summary that omitted an orphan payment passed, with or without a schema.
- **P4-02:** A report path naming a file that did not exist passed.
- **P4-03:** The shipped reconciliation task enabled neither independent review nor any check of the figures.
- **P4-04:** The live model's report, written by its code, was close to correct. Its final structured answer retyped the figures and invented every invoice id. The invented rows summed to +$300 against a net difference of −$2,074.74.

JSON Schema cannot establish correctness, and the runtime took both the file and the figures on the model's word. The generic runtime must stay free of domain logic (ADR-19). See [system context and glossary](../SYSTEM-CONTEXT.md).

## Decision
Every candidate result passes a validation pipeline run by the runtime. Each stage runs only if the earlier ones passed:

1. **Deliverables.** Required deliverables are present, nothing undeclared is returned, and values match their schemas. This stage always runs: `deterministic_checks: false` is kept for contract compatibility and cannot switch it off.
2. **Files** (VAL-02, VAL-03, VAL-06).
   - **Kinds.** A deliverable has a `kind`:
     - `value` (as before);
     - `artifact`: the model returns the path of a file it wrote under `/out`, with a declared `media_type`: JSON, CSV, Markdown or plain text;
     - `structured`: a JSON file whose *content* becomes the deliverable.
   - **The runtime opens the file itself:**
     - one path component at a time, without following symbolic links;
     - only inside `/out`;
     - only a regular file, non-empty and within `max_bytes`.
     - It then checks the format (UTF-8; valid JSON or CSV) and applies the schema to the content.
   - **A copy is kept.** The runtime copies the file into a per-cycle evidence folder that no worker mounts, and hashes it with SHA-256. Checks and the result manifest (`Result.artifacts`) use that copy, so later changes to `/out` cannot alter what was validated. The copy is kept after the worker is destroyed.
   - **The model cannot replace the file.** A structured deliverable *is* the file's content. The model cannot substitute its own retelling: an inline object where a file is required is a deficiency.
3. **Registered checks** (VAL-01, VAL-04, VAL-05).
   - **What a check is.** An operator-supplied program that tests task-specific rules: independent recalculation, business rules, consistency between deliverables.
   - **Registration.** Checks are registered in `runtime.yaml` (`checks:`) with an id, a version, a command and the SHA-256 digest of their code directory. Symbolic links, special files and `__pycache__` are refused. The digest is verified at load and again before every run, and `crowsnest-runtime checks digest` prints it.
   - **Isolation.** Each run happens in a fresh hardened worker with no network. The worker sees, read-only, only:
     - the evidence copies (`/evidence`);
     - the task's shared workspaces (`/shared`);
     - the check's code (`/check`).
     It sees neither the agent's live `/out` nor its scratch space.
   - **Protocol** (version 1, documented in `validation/checks.py`): JSON on stdin, and a JSON verdict `{passed, findings}` on stdout.
   - **Failures.** Findings are deficiencies, so the agent may correct them, and they reach the model as untrusted data. A check that cannot give a verdict fails validation closed (`validation_unavailable`), with no correction cycle. That covers:
     - code that no longer matches its digest;
     - a crash or a timeout;
     - output that is not a verdict;
     - missing parameters or data.
   - **Domain logic stays out of the core.** The reference reconciliation check lives in `examples/live-reconciliation/checks/`.
4. **Independent review** (ADR-39), unchanged in role.
   - It now receives the canonical deliverables, the text of captured artifacts as untrusted data, and the list of checks already passed.

**Mandatory validation** (VAL-07):
- Tasks name checks (with parameters) in `validation_policy.checks`.
- Operator policy can require checks, never remove them: per risk class (`policy.risk_classes.<class>.checks`), and per agent (`validation.agents.<agent>`, with `checks` and `independent_review`). The agent rule applies whatever risk class a director picks.
- A required check without the task's parameters cannot judge, so it fails closed.
- Unknown checks reject the task. File deliverables or checks without an execution environment reject the task.

**Evidence** (VAL-08):
- Every validation pass produces a `ValidationRecord`, recording:
  - the stages run;
  - the deficiencies;
  - the artifact manifest;
  - each check's id, version, digest, verdict and findings;
  - the reviewer.
- Records are kept across correction cycles in the result (`validation_evidence`), in checkpoints and in the `validation.passed` / `validation.failed` events (hashes and verdicts, no file content). `task.completed` carries the artifact manifest.

**Evaluations** (VAL-09):
- An evaluation case can declare `environment.shared` fixture folders. It then runs in a real isolated worker on fresh copies of synthetic data, under the full pipeline including registered checks.
- Fixture contents count towards the suite digest.
- Evaluation applies the operator's policy except *model* review, because the reviewer is a separate definition with its own evaluation. Mock-only cases (behavioural tests) also skip policy-required checks, which they cannot run.
- The shipped analyst suite adds a full reconciliation of a *variant* dataset, run twice. The example gains a reviewer definition with its own suite.

## Consequences
- **Tasks that return files must declare them as file deliverables.** Otherwise the result carries an unverified path, exactly as before.
- **Checks are operator code.** They run isolated but see the task's shared data. Like agent definitions, they are versioned and pinned, and changes to them are reviewed like code.
- **SELinux hosts.** Check code directories are relabelled for container access (the `z` mount option), like workspaces.
- **Changes for existing callers:**
  - A harness that runs file-deliverable tasks without an execution environment now gets `environment_unavailable` instead of a validation verdict.
  - Evaluation reports gain validation fields.
