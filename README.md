# Crows Nest — Generic Agent Runtime

A reusable, locally deployable agent execution engine for Crows Nest directors (Penny, Ava), specialists and validators. The core runs on its own; Crows Nest services are reached through replaceable adapters.

**Status:** Phases 1–2 (standalone slice, secure execution) of the [build plan](docs/BUILD-PLAN.md). Not production-ready: no durable checkpoints, scheduler, independent validator, approval workflow or Crows Nest adapters yet.

Start with the [design package](docs/README.md).

## Layout
| Path | Contents |
|---|---|
| `src/crowsnest_runtime/core` | Contracts, ports (interfaces) and the execution loop. Stdlib + pydantic only. |
| `src/crowsnest_runtime/policy` | Scope narrowing and tool authorisation, enforced outside the model. |
| `src/crowsnest_runtime/registry` | Versioned agent definitions and their approval lifecycle. |
| `src/crowsnest_runtime/validation` | Deterministic result checks. |
| `src/crowsnest_runtime/adapters` | Standalone adapters: model router, scripted model, local tools, event sinks. |
| `src/crowsnest_runtime/execution` | Isolated Docker workers, workspaces and the task terminal. |
| `src/crowsnest_runtime/config` | YAML configuration loader. |
| `config/` | Deployment settings (`runtime.yaml`), agent definitions (`agents/`) and skills (`skills/`). |
| `docker/` | Worker image. |
| `examples/tasks/` | Example task contracts. |

## Development
```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
make test            # unit and integration tests (fake backend)
make lint
make test-docker     # builds the worker image and runs real-container isolation tests
```

## Configuration
All configuration is YAML and validated strictly: an unknown or misspelt key is an error.

- `config/runtime.yaml` sets the mandatory global ceiling: the highest side-effect class (`read`, `prepare`, `modify`, `execute`) and tools that are always denied.
- `config/agents/<name>.yaml` holds one versioned agent definition: its single approved model, prompt, tool restriction and side-effect ceiling. A definition only runs once it has an `activation` block naming the human approver and evaluation evidence. A change to an agent is a new `version`.
- `config/skills/<name>.yaml` holds one skill: versioned instructions an agent can load on demand. Skills never grant permissions.
- `execution:` in `runtime.yaml` turns on Docker workers (`backend: docker`) and sets the image, workspace root and resource limits. Worker hardening cannot be configured off.
- `credentials:` in `runtime.yaml` maps a credential id to the *name* of an environment variable. Secret values never go in config files.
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
