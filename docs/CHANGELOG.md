# Changelog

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
