# ADR-35: Implementation language, packaging and configuration format

**Date:** 2026-12-02

**Status:** Proposed; resolves part of the "language and packaging" open decision in BUILD-PLAN.md.

## Context
The design package leaves language, packaging and configuration format open. Other Crows Nest services (Brain, Librarian, Service Boilerplate) use Python 3.11+, setuptools with a `src/` layout, pydantic v2, pytest and ruff. The operator asked for configuration to be human-readable and easy to edit. See [system context and glossary](../SYSTEM-CONTEXT.md).

## Decision
- Python ≥ 3.11, setuptools `src/` layout, pydantic v2 for versioned contracts, pytest and ruff (line length 100), matching sibling services.
- The core (`crowsnest_runtime.core`) depends only on the standard library and pydantic; a test enforces this (ADR-19).
- Configuration is YAML, parsed only with `yaml.safe_load` and validated by the same strict contracts the runtime uses. Unknown keys are errors. Enumerations accept readable names (`read`, `modify`, `high`).
- Files: `config/runtime.yaml` (mandatory global policy), `config/agents/*.yaml` (one versioned definition per file, with an optional human `activation` record), and task contract files for local runs and evaluations.

## Consequences
Configuration is reviewable in pull requests and diffable. Typos fail loudly instead of being ignored. The YAML `activation` record is an interim form of human approval until the Phase 4 approval and evaluation workflow exists; it must not be writable by agents. (Superseded for activation by ADR-40: the record must now point to a passing, digest-bound evaluation report.) Durable store, queue and container backend remain open.

## Verification
`tests/test_config.py` (loading, strictness, unsafe-tag refusal, policy narrowing) and `tests/test_units.py::test_core_has_no_infrastructure_imports`.
