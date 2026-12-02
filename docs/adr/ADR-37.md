# ADR-37: OpenAI-compatible model adapter and standalone CLI

**Date:** 2026-12-02

**Status:** Proposed. Standalone increment after Phase 2; independent of Phase 3.

## Context
The runtime could only run with a scripted model. Crows Nest already exposes an LLM Gateway with an OpenAI-compatible API (`/health`, `/v1/models`, `/v1/chat/completions`) that maps the logical model `quark-reconciliation` to `Qwen/Qwen3-8B` on a local vLLM server. ADR-06 requires provider neutrality and one pinned model per agent; ADR-19 requires a core without Crows Nest dependencies; ADR-25 and ADR-31 require untrusted content and credentials to stay out of instruction and log channels. See [system context and glossary](../SYSTEM-CONTEXT.md).

## Decision
- Add `OpenAICompatibleModelAdapter` behind the existing `ModelAdapter` port. It speaks plain chat completions and contains no Crows Nest-specific code; the gateway is one possible endpoint.
- Use a JSON reply protocol (`plan`, `tool_call`, `load_skill`, `final`) rather than provider-native tool calling. Each reply is validated strictly against a per-kind schema (unknown fields rejected); planning turns accept only plans. One bounded format-repair retry is allowed, then the call fails and the runtime fails the task closed. Native tool calls are rejected.
- Trusted system instructions go in the system message. Untrusted messages (tool output, retrieved context) are wrapped in escaped `<untrusted_data>` blocks in user messages. Earlier assistant turns are replayed in the same protocol format.
- Endpoints, model ids, timeouts, token limits and provider parameters come only from operator YAML (`models:` in `runtime.yaml`). URLs with credentials, queries or fragments are refused; redirects are never followed; reserved request fields cannot be overridden through `extra_body`.
- Pinning: the router serves each agent only its pinned `ModelRef`; the adapter refuses requests for any other ref; `expected_upstream_model` checks the provider-reported model on every response.
- Usage: provider-reported tokens are recorded per call (`usage.source = provider`). Missing usage is either estimated and marked `estimated`, or treated as an error (`on_missing_usage: fail`).
- Credentials: an optional bearer token is leased per call from the credential broker by id, sent only as a header and scrubbed from errors.
- The adapter runs in the runtime process on the host. Workers keep `network: none`.
- Add a standalone CLI (`crowsnest-runtime agents | validate | run | show`) and a `terminal.python` tool (code passed on stdin) alongside `terminal.exec`, plus host-side `workspace.list`, `workspace.read` and `output.write` tools confined to the task's mounts.
- Add a loop guard: two identical failing tool calls produce a trusted runtime notice; a third pauses the task with `no_progress` (ADR-09, FR11).

## Consequences
Any OpenAI-compatible endpoint can drive the runtime without code changes. Strict validation means weaker models fail closed more often instead of acting on malformed output. Model quality now dominates task success. Measured with Qwen3-8B through the gateway (2026-12-02):
- Non-thinking mode: the agent works autonomously and usually reports correct totals, but regularly misses or mislabels discrepancies and sometimes repeats broken code (now stopped by the no-progress guard).
- Thinking mode (gateway upstream timeout raised to 600 s, `max_output_tokens` 16384): one of three runs passed the full acceptance check (task `3b493b40-7cf5-42c2-a1de-a75de3855831`: read both files, computed every figure in one `terminal.python` run, saved the report, all figures independently verified). The other two completed with correct totals but a wrong sign or a missing ID on one discrepancy, and were caught by the independent check. Runs take 3 to 7 minutes.
- An 8B model is therefore a proof of integration, not a production-grade analyst. The acceptance test is a capability check for the configured model and stays opt-in.

## Verification
`tests/test_openai_adapter.py` (translation, strict validation, failures, identity, usage, credentials, redirects, timeouts), `tests/test_cli.py` (CLI against a local OpenAI-compatible stub; workspace file tools), and the opt-in `tests/test_live_inference.py` (`CROWSNEST_LIVE_LLM=1`), which checks the agent's figures against an independent calculation.
