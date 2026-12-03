# Changelog

## [0.3.0] — Unreleased — Real LLM integration (standalone increment)
### Added
- `OpenAICompatibleModelAdapter`: chat-completions adapter with a strict JSON reply protocol for `plan`, `tool_call`, `load_skill` and `final`; one bounded format-repair retry; typed errors for connection failures, timeouts, HTTP errors, malformed or truncated replies and identity mismatches.
- Model pinning with upstream identity checks; provider-reported token usage (or explicitly estimated usage) on every `model.responded` event.
- Operator-only endpoints from YAML (`models:`); redirects never followed; reserved request fields protected; optional bearer token from the credential broker, scrubbed from errors.
- Standalone CLI: `crowsnest-runtime agents | validate [--check-models] | run | show`.
- `terminal.python` tool (code on stdin) and host-side `workspace.list`, `workspace.read`, `output.write` tools confined to the task's mounts.
- No-progress guard: identical failing tool calls warn, then pause with `no_progress`.
- Live reconciliation example (`examples/live-reconciliation/`, synthetic data) and opt-in live acceptance test.
- ADR-37.
### Fixed
- Failed tool calls now return their diagnostic output (e.g. stderr) to the agent as untrusted data.
- Event redaction no longer hides token counters such as `prompt_tokens` or `tokens`.
### Verified
- Live acceptance passed with Qwen3-8B in thinking mode via the LLM Gateway (1 of 3 runs; the failures were caught by the independent check). See ADR-37.

## [0.2.0] — Unreleased — Phase 2 secure execution
### Added
- Isolated per-task Docker workers (ADR-36): non-root, read-only root filesystem, all capabilities dropped, `no-new-privileges`, no network, CPU/memory/PID limits, SELinux-aware mounts. Hardening is fixed in code.
- Mount and worker-spec validation that refuses container runtime sockets, system paths, root users and credential-like environment variables.
- Private task workspaces (scratch deleted, `/out` retained) and shared workspaces by explicit read/write grant; write grants need a MODIFY ceiling.
- Dedicated terminal tool (`terminal.exec`) running inside the worker, with timeouts and output limits.
- Worker always destroyed on every exit path; `environment.ready` / `environment.released` events.
- Credential broker interface; secrets leased per call to tool adapters only and scrubbed from outputs and errors. Static and environment-variable brokers.
- Skills: discovery, on-demand loading, speciality restriction; loading never grants permissions.
- YAML: `execution`, `credentials` (environment-variable names only) and `skills_dir` sections; example skill; worker Dockerfile; Makefile.
- ADR-36 (container backend).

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
