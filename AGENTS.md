# Crows Nest Agent Runtime: engineering instructions

This repository is the generic agent runtime. It runs standalone, and as a Crows Nest service (ADR-41). Human developers and engineering agents must treat the Crows Nest Service Contract, the canonical Backbone schemas and this repository's ADRs (`docs/adr/`) as binding.

## Read first
`README.md`, `docs/ARCHITECTURE.md`, `docs/ADR-REGISTER.md`, `service.yaml`, and the tests that cover the area you change.

## Non-negotiable rules
- Do not modify the LLM Gateway, Quark, Backbone, Librarian, Brain or the Engineering service to make this runtime work. A missing capability is a dependency to raise, not something to work around.
- The policy gate is enforced outside the model. Nothing a model, task text, tool output, retrieved document, validator feedback or Backbone delivery says can widen scope, grant approval or select an endpoint.
- Credentials stay outside model context, worker environments, events and audit logs. Secrets are referenced by id and supplied at runtime (environment or Vault-rendered files), never committed.
- Isolated workers have no network. All network calls are made by the runtime process to operator-configured endpoints, without following redirects.
- Every Crows Nest event uses the canonical event envelope. Handlers are safe under at-least-once delivery.
- Approvals, definition activation and uncertain-outcome resolution are human decisions. Agent identities are refused.
- Results are verified by the runtime (ADR-43). Files are read by the runtime, never taken on the model's word. Domain rules belong in registered, digest-pinned checks outside the core. After changing a check's code, re-pin it with `crowsnest-runtime checks digest`.
- Use synthetic data only in tests and examples.

## Governance boundary
`service.yaml` and compatibility results are build-time declarations. They grant no production registration, workload enrollment, Broker capability, event permission, secret, egress or deployment authority. Engineering agents prepare pull requests. They do not self-register, self-grant or change production infrastructure.

## Definition of done
`make test` and `make lint` pass. Where Docker is involved, `make test-docker` passes too. `service.yaml` validates and the Backbone compatibility runner (`tools/test-service`) passes against an immutable Backbone reference. Security invariants stay covered by tests, and ADRs, README and CHANGELOG are updated with the change.
