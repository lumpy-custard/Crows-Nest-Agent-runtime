# ADR-45: Mandatory validation coverage

**Date:** 2026-12-05

**Status:** Proposed; Phase 4.3. Remediates the Phase 4.2 acceptance finding P4.2-01 (work packages VAL-15 to VAL-19). Extends ADR-43 and ADR-44. Extended by ADR-46 (authoritative source integrity).

## Context
**P4.2-01 (High).** A required check ran and passed without examining the financial report. The shipped reference check let a task choose its `report` parameter, and the parameter was optional. A task that omitted it got only the summary checked, so a correct summary with a wrong-sign report completed with `validation.passed`.

The policy required the check to *run*. It did not require the check to *cover* every deliverable the operator meant it to examine. Covering them depended on three things the director controls:
- the check's parameters;
- which deliverables the task declares;
- their kinds (an unverified `value` instead of a verified file).

The generic parameter mechanism (ADR-44) worked as configured. What was missing was a way for the operator to state required coverage, and for the runtime to confirm it.

The operator decides *what* is validated. A director selects inputs within authorised bounds. Domain rules stay outside the core (ADR-19).

## Decision
**1. Parameters that decide coverage are fixed by the operator (VAL-15).** In a check's registration, any parameter that selects what the check examines is `fixed`. A task may omit it, and then the operator's value applies. A task may repeat it. A task may never redirect it, blank it or set it to null. The shipped reference check fixes `summary: reconciliation_summary` and `report: report_path`. A task chooses only its source data (`invoices`, `payments`), within the operator's pattern.

**2. Deliverable-bound parameters (VAL-15).** A parameter rule can declare that its value names a deliverable, and which kinds and media types are acceptable:

```yaml
params:
  summary: {fixed: reconciliation_summary, deliverable: {kinds: [structured]}}
  report:  {fixed: report_path, deliverable: {kinds: [artifact], media_types: [text/markdown]}}
```

When the task is admitted, before any work is done, each named deliverable must:
- be declared by the contract;
- be `required`;
- be of an accepted kind and media type.

Otherwise the task is rejected with `insufficient_validation_coverage`. A director therefore cannot remove a mandatory deliverable, make it optional, or downgrade it from a verified file (`structured`, `artifact`) to an unverified `value`.

**3. A pass must confirm its coverage (VAL-15, VAL-16).** The check protocol (v1) gains an optional `checked` list in the verdict, with one `{"deliverable", "sha256"}` per deliverable the check examined. For a check with deliverable-bound parameters, `passed: true` counts only if `checked` names every such deliverable. For files, each must carry the SHA-256 of the runtime's evidence copy. Anything else means the check could not give a verdict, and validation fails closed (`validation_unavailable`) with no correction cycle. That covers:
- coverage not reported;
- coverage only partly reported;
- a hash of some other file.

Checks without deliverable-bound parameters need not report coverage, so existing non-financial checks are unaffected.

**4. Defence in depth in the reference check (VAL-16).**
- **Required parameters.** It requires `summary`. It also requires `report` unless `scope: summary_only` is set explicitly; reduced coverage never comes from an omission.
- **Evidence only.** It reads only the runtime's evidence copies, and verifies each against the SHA-256 the runtime recorded. It confirms that a structured summary's value is that file's content.
- **Refusals.** It refuses to judge (exit 2, fail closed) on a missing parameter, an unknown parameter, an unhashed or tampered copy, or a substituted summary value.
- **Coverage.** It reports what it examined.

Decoy files the agent writes are irrelevant: only the deliverables named in the final answer are captured, hashed and checked.

**5. Audit evidence (VAL-16).** Each check outcome in the validation evidence now records:
- `params`: the effective parameters after the operator's rules;
- `covered`: what the check confirmed it examined, with hashes.

These appear in the result's `validation_evidence`, in checkpoints and in `validation.passed` / `validation.failed` events. They contain names and hashes, never file content. `validation.passed` and `task.completed` are emitted only when every check passed.

**6. Reduced coverage needs an authorised profile (VAL-17).** A workflow that legitimately checks less, such as a summary-only reconciliation, gets its own registered check. That check uses the same code, but `scope: summary_only` is fixed and `report` is absent. Operator policy names that check for that workflow, through a risk class or an agent rule. A director can still name the profile; under the shipped configuration it is simply not registered.
- **The full check cannot be narrowed by the task.** `scope` is not a parameter the full check accepts.
- **Naming a weaker profile displaces nothing.** Where an agent rule (`validation.agents.<agent>.checks`) requires the full check, that check still runs, and still needs its deliverables.

**How specialist agents declare mandatory coverage.**
- The operator requires checks per agent (`validation.agents.<agent>`) or per risk class (`policy.risk_classes.<class>.checks`).
- In each check's registration, every parameter that selects what the check examines is `fixed` and carries a `deliverable` rule.
- Agent rules apply whatever risk class a director picks.

## Consequences
- **Earlier rejection.** A task that cannot give a required check its coverage is refused at admission, before any work, instead of failing validation later. New rejection reason: `insufficient_validation_coverage`.
- **Operators register coverage.** A check that examines deliverables should declare them as deliverable-bound parameters. Otherwise the runtime cannot confirm its coverage, and its `checked` list is only recorded, not enforced.
- **Check authors report coverage.** Check code must report `checked` with the evidence hashes, or a pass with deliverable-bound parameters fails closed. The reference check is updated and re-pinned.
- **Evidence size.** Validation evidence and events grow slightly (parameters and hashes per check).
- **Out of scope.** REV-01 to REV-03, AGT-01, AGT-02, ART-01 and DEP-01 are separate workstreams. Live inference stays disabled during Phase 4.3 controlled acceptance.
