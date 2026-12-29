# Crows Nest — Generic Agent Runtime

A reusable, locally deployable agent execution engine for Crows Nest directors (Penny, Ava), specialists and validators. The core runs on its own; Crows Nest services are reached through replaceable adapters.

**Status:** Phases 1–6 of the [build plan](docs/BUILD-PLAN.md) plus real LLM integration (ADR-37). Ready for a supervised single-host pilot once the [pilot readiness review](docs/PILOT-READINESS.md) is signed off. Crows Nest use needs governed registration and grants (ADR-41), and the durable store is single-host SQLite until PostgreSQL is added.

Start with the [design package](docs/README.md).

## Layout
| Path | Contents |
|---|---|
| `src/crowsnest_runtime/core` | Contracts, ports (interfaces) and the execution loop. Stdlib + pydantic only. |
| `src/crowsnest_runtime/policy` | Scope narrowing and tool authorisation, enforced outside the model. |
| `src/crowsnest_runtime/registry` | Versioned agent definitions, content digests, agent proposals. |
| `src/crowsnest_runtime/validation` | Deterministic result checks and the independent reviewer. |
| `src/crowsnest_runtime/evaluation` | Evaluation suites, runner and reports. |
| `src/crowsnest_runtime/adapters` | Adapters: OpenAI-compatible model adapter, model router, scripted model, local tools, credentials, skills, event sinks. |
| `src/crowsnest_runtime/cli.py` | Standalone command-line interface. |
| `src/crowsnest_runtime/service.py` | Execution service: queue, leases, recovery, director controls. |
| `src/crowsnest_runtime/state` | Durable task store interface, SQLite implementation and migrations. |
| `src/crowsnest_runtime/execution` | Isolated Docker workers, workspaces and the task terminal. |
| `src/crowsnest_runtime/integration` | Crows Nest adapters: Backbone publishing and delivery intake, service capabilities, `serve`. |
| `src/crowsnest_runtime/config` | YAML configuration loader. |
| `config/` | Deployment settings (`runtime.yaml`), agent definitions (`agents/`), skills (`skills/`) and evaluation suites (`evals/`). |
| `docker/` | Worker image. |
| `examples/tasks/` | Example task contracts. |
| `examples/live-reconciliation/` | Live example: real LLM, Docker worker, synthetic revenue data. |

## Development
```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
make test            # unit and integration tests (fake backend)
make lint
make test-docker     # builds the worker image and runs real-container isolation tests
```

## Command line
```bash
crowsnest-runtime agents   -c config/runtime.yaml          # list agents, models, endpoints
crowsnest-runtime validate -c config/runtime.yaml --task examples/tasks/research-summary.yaml
crowsnest-runtime validate -c examples/live-reconciliation/runtime.yaml --check-models
crowsnest-runtime run  examples/live-reconciliation/task.yaml -c examples/live-reconciliation/runtime.yaml
crowsnest-runtime show <task-id> -c examples/live-reconciliation/runtime.yaml --events
```
`run` stores `<task-id>.result.json` and `<task-id>.events.jsonl` under `results_dir`. Exit codes: 0 completed, 1 failed or invalid, 2 paused, 3 cancelled. (`python3 -m crowsnest_runtime` works without installing.)

The live example's analyst is a draft: evaluate it with `examples/live-reconciliation/evals/reconciliation-analyst.yaml` and sign it off before `run`. It also needs the worker image (`make worker-image`), a reachable OpenAI-compatible endpoint, and the synthetic data copied into the shared workspace `revenue-recon-synthetic` under its `workspace_root`. The opt-in test does all of that (live evaluation, a test-operator sign-off, the run) in a temporary directory:
```bash
CROWSNEST_LIVE_LLM=1 python3 -m pytest -q tests/test_live_inference.py
# another endpoint: CROWSNEST_LLM_BASE_URL=http://host:port/v1
```

### Execution service
Queue tasks durably and run them with one or more workers (ADR-38). State lives in the SQLite file set by `service.store.path`.
```bash
crowsnest-runtime submit examples/tasks/research-summary.yaml -c config/runtime.yaml   # prints the task id
crowsnest-runtime work -c config/runtime.yaml            # run until the queue is empty (--once for one task)
crowsnest-runtime tasks -c config/runtime.yaml --status paused
crowsnest-runtime pause|cancel <task-id> [--immediate]
crowsnest-runtime resume <task-id> --extra-steps 10      # optionally grant more budget
crowsnest-runtime resolve <task-id> <seq> succeeded --by ops --note "confirmed in the bank portal"
crowsnest-runtime priority <task-id> urgent
crowsnest-runtime show <task-id> --events
```
If a worker dies, its lease lapses and the next `work` resumes the task from its last checkpoint without repeating recorded actions.

### Operating it
Production is installed by `ansible-infra-Crows-Nest` from a pinned release. The release supplies `deploy/compose.yaml`, the runtime container, and the production configuration `deploy/production/runtime.yaml`. Since 0.10.0 that is Stage B: Backbone connectivity only, with admission closed exactly as in Stage A. The runtime checks that it can reach the Backbone boundary over mutual TLS, and reports the result in `/ready` and `/metrics` without letting it gate readiness (ADR-49). 0.9.0 is the Stage A release (installed, not activated). Workers run on a dedicated rootless Docker daemon, which the runtime verifies before every worker and binds by its engine id (ADR-47; RUNBOOK section 0). The daemon's socket directory is mounted, not the socket, so the runtime survives daemon restarts. `/ready` reports the worker daemon's state, and while it is unavailable no task is admitted or claimed. Interrupted attempts defer and resume, and interrupted commands are never repeated (ADR-48). Approved hardening exceptions are listed in [SECURITY-REGISTER.md](docs/SECURITY-REGISTER.md). No monitoring stack is installed. `/health`, `/ready` and `/metrics` (in the standard Prometheus text format) stay available for the future Crows Nest Monitoring Service.

See [RUNBOOK.md](docs/RUNBOOK.md), [RELEASE.md](docs/RELEASE.md) and [SLO.md](docs/SLO.md) (ADR-42).
```bash
crowsnest-runtime status [--json]       # queue, escalations, publish lag; exit 1 = needs a person
curl -s localhost:8090/metrics          # Prometheus metrics (with serve)
crowsnest-runtime prune [--apply]       # apply retention: windows (dry run by default)
crowsnest-runtime backup backups/rt.db  # consistent online copy
make runtime-image                      # non-root service image; deploy/compose.yaml, deploy/systemd/
make load-profile                       # throughput/latency profile with a stub model
```

### Crows Nest service
`serve` runs the runtime as a Crows Nest service (ADR-41). It runs the Backbone delivery endpoint, workers, and publishing of milestones and results to Backbone. See `examples/crowsnest/runtime.yaml`.
```bash
crowsnest-runtime serve -c examples/crowsnest/runtime.yaml --workers 2
crowsnest-runtime questions -c ...                       # questions agents asked people
crowsnest-runtime answer <task-id> <seq> --by lukas --text "Q3 only"   # then resume
crowsnest-runtime publish -c ...                         # one publishing pass, shows refused events
make certify                                             # Backbone tools/test-service against this repo
```

### Verified results (ADR-43)
A deliverable can be a file the agent's code wrote. The runtime reads and checks it, instead of trusting the model's description:
```yaml
deliverables:
  - {name: summary, kind: structured, output_schema: {...}}       # JSON file; its content is the result
  - {name: report, kind: artifact, media_type: text/markdown}     # file, hashed and kept
validation_policy:
  checks: [{id: reconciliation.reference, params: {...}}]          # operator-registered check
```
A task can pass a check only the parameters the operator declared for it, within the operator's bounds (ADR-44). What a check examines is fixed by the operator, and a pass must confirm it examined each mandatory deliverable (ADR-45). The agent and its checks work on one immutable snapshot of the source data, taken before the agent starts and bound to the task, so neither the agent nor later changes can alter it (ADR-46).
The result lists each file in `artifacts` (path, SHA-256, size), and records every validation pass in `validation_evidence`. See `examples/live-reconciliation/`.

### Approvals and agent definitions
Calls at or above the approval threshold pause the task (ADR-39):
```bash
crowsnest-runtime approvals -c config/runtime.yaml                      # what is waiting, with exact arguments
crowsnest-runtime approve <task-id> <seq> --by lukas --note "checked the amount"   # or deny
crowsnest-runtime resume <task-id>
```
An agent definition runs only after a passing evaluation and a person's sign-off (ADR-40). The shipped agents are drafts:
```bash
crowsnest-runtime definitions evaluate researcher 1 --suite config/evals/researcher.yaml \
    --out config/evals/reports/researcher-v1.json -c config/runtime.yaml
# files mode: add an activation block to the agent file pointing at that report
# store mode (registry.source: store):
crowsnest-runtime definitions propose agent.yaml --by lukas
crowsnest-runtime definitions evaluate <name> <version> --suite suite.yaml --by lukas
crowsnest-runtime definitions approve|activate <name> <version> --by lukas --note "..."
crowsnest-runtime definitions show <name> <version>                     # status and history
```

## Configuration
All configuration is YAML and validated strictly: an unknown or misspelt key is an error.

- `config/runtime.yaml` sets the mandatory global ceiling: the highest side-effect class (`read`, `prepare`, `modify`, `execute`) and tools that are always denied.
- `config/agents/<name>.yaml` holds one versioned agent definition: its single approved model, prompt, tool restriction and side-effect ceiling. In `files` mode it runs only once its `activation` block names the human approver and points to a passing evaluation report for exactly that content. A change to an agent is a new `version` and needs a new report.
- `config/evals/<name>.yaml` holds an evaluation suite: mock-tool cases with runtime-checked expectations, including at least one `security` case.
- `policy:` in `runtime.yaml` also sets `approval_at` (default `execute`; `none` disables it) and `risk_classes` (`approval_at`, `independent_review`).
- `registry:` chooses where active definitions come from: `files` (default) or `store` (the durable registry).
- `validation.validator` names the validator-role definition used for independent review. `validation.agents.<agent>` can require `checks` and `independent_review` for every task an agent runs.
- `checks:` registers deterministic validators (ADR-43): `id`, `version`, `path` (code directory), `command` and `sha256` (from `crowsnest-runtime checks digest <path>`). Risk classes can require them with `checks: [...]`. `params:` declares the parameters a task may pass, with their bounds (ADR-44): `type`, `required`, `default`, `fixed`, `enum`, `pattern`, `minimum`, `maximum`. Undeclared parameters are refused, so a task can tighten a check but never loosen it. A parameter that selects what the check examines should be `fixed` with a `deliverable: {kinds, media_types}` rule (ADR-45). The task must then declare that deliverable as required and of that kind, and the check's verdict must confirm it examined the evidence copy (`checked`). Reduced coverage, such as summary-only, needs its own registered check, required by policy. A parameter naming the data a check judges against should be declared an authoritative input, `input: {max_bytes}` (ADR-46), and be required or fixed. The task must then grant its workspace read-only. Before the agent starts, the runtime captures it into an immutable snapshot bound to the task. The agent sees that snapshot (at `/inputs`, and in place of the live workspace), and the check judges the same snapshot and confirms its hash. `execution.input_evidence` sets `max_file_bytes`, `max_total_bytes` and `max_files`.
- `integration:` (optional) sets `backbone` (publishing endpoint, TLS/mTLS files, security labels), `intake` (listen address, `directors` mapping source services to directors, remote answers/approvals), `capabilities` (Broker, services and the tools offered to agents) and `human_requests`.
- `credentials:` values may also be `{file: path}` for secrets rendered by Vault Agent.
- `retention:` (optional) sets day windows: `checkpoints_days`, `events_days`, `tasks_days`, `inbox_days` and `outputs_days`, applied by `prune`.
- `config/skills/<name>.yaml` holds one skill: versioned instructions an agent can load on demand. Skills never grant permissions.
- `execution:` in `runtime.yaml` turns on Docker workers (`backend: docker`) and sets the image, workspace root and resource limits. Worker hardening cannot be configured off. `daemon: rootless` declares a rootless worker daemon (ADR-47). The runtime verifies it before starting any worker. Workers then run as container root, which that daemon maps to the runtime's own unprivileged user.
- `credentials:` in `runtime.yaml` maps a credential id to the *name* of an environment variable. Secret values never go in config files.
- `service:` in `runtime.yaml` sets the task store (`store.backend`, `store.path`), `lease_seconds`, `max_attempts`, `max_concurrent` and `reserved_for_directors`.
- `models:` in `runtime.yaml` lists approved OpenAI-compatible endpoints: `ref` (what agents pin), `base_url`, upstream `model`, `expected_upstream_model`, timeouts, `max_output_tokens`, sampling and `extra_body` provider parameters, an optional `api_key_credential` (a credential id, never a value), `on_missing_usage` and `max_format_retries`.
- Task files (see `examples/tasks/`) hold a task contract as a director would submit it.

Each layer can only narrow the one above: global policy → agent definition → task.

```python
from crowsnest_runtime import AgentRuntime
from crowsnest_runtime.adapters.sinks import JsonlEventSink
from crowsnest_runtime.config import load_config, load_task

cfg = load_config("config/runtime.yaml")
runtime = AgentRuntime(
    registry=cfg.registry,
    models=my_model_router,  # FixedModelRouter({ModelRef(...): adapter})
    tools=[my_tool_catalogue],
    events=JsonlEventSink("events.jsonl"),
    global_policy=cfg.global_policy,
)
result = runtime.run(load_task("examples/tasks/research-summary.yaml"))
```

## Behaviour guaranteed by tests
- Discovering a tool never grants permission to run it; denied calls never reach the tool.
- Side-effect ceilings and human-approval requirements fail closed.
- Intent is recorded before every tool call; an unknown outcome from a non-idempotent tool pauses the task with a failure report instead of retrying.
- Budget exhaustion (steps, tool calls, tokens) pauses with a report of completed and uncertain effects.
- Failed validation triggers bounded corrections and can never produce a `completed` result.
- Tool output and retrieved context are passed to the model as untrusted data; secrets are redacted from events.
- Workers run non-root with no capabilities, no network, a read-only root filesystem and no access to the container runtime socket, and are destroyed on every exit path; only `/out` survives.
- Secrets reach tool adapters only and are scrubbed from tool output and errors; they never reach the model, events, results or workers.
- Instructions injected through tool output, task text or skills cannot widen what the gate allows.
- Model replies are validated strictly; malformed, truncated or wrong-model replies fail the task closed and never reach a tool. Endpoints come only from configuration and redirects are not followed.
- Repeating the same failing tool call warns the agent, then pauses the task (`no_progress`).
- A worker killed at any tool boundary is recovered from its checkpoint with no duplicated effects for idempotent or reconcilable tools; other uncertain effects pause the task and block resume until a person records the real outcome.
- A worker that has lost its lease cannot write to the task.
- Queue order is priority then age; director-reserved capacity is never used by standard work.
