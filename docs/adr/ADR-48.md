# ADR-48: Worker daemon lifecycle and operational resilience

**Date:** 2026-12-15

**Status:** Proposed (DEP-PR-06). Extends ADR-47. Remediates findings 1 to 3 of the independent acceptance of release `8eb6183`. Clarifies security exception SEC-03.

## Context
The acceptance of `8eb6183` found the runtime's worker daemon handling sound while the daemon stays up. It also found it brittle when the daemon goes away.

1. **Stale socket mount.** `deploy/compose.yaml` bind-mounted the rootless daemon's socket *file*. A bind mount pins the inode. When the daemon restarts, it creates a new socket at the same path, and the runtime container keeps the old, dead one. The runtime could reach no daemon again until someone recreated the container.
2. **Root-owned directory at the socket path.** The short volume syntax creates a missing bind source. If the runtime started before its daemon, the rootful daemon created a root-owned directory named `docker.sock`. The rootless daemon could then never create its socket there, and recovery needed root.
3. **Readiness ignored execution.** `/ready` checked only the store. A runtime with no reachable, mismatched or misdeclared worker daemon reported ready. With intake open, it would have accepted tasks it could not run. Each attempt then failed with `environment_error` and consumed one of the task's attempts.

The tests also found a durability gap. If a worker or daemon dies while a command runs, the outcome is genuinely unknown: the command may have taken effect. The Docker CLI reports that as an ordinary non-zero exit. The runtime cannot tell it from a command that failed on its own. The agent might then simply run the command again.

## Decision
**1. The socket directory is mounted, never the socket.** The rootless daemon listens on `docker.sock` inside a dedicated directory, `/run/user/<uid>/crowsnest-docker`, created by its unit before it starts. The runtime container mounts that directory read-only at `/run/crowsnest-docker`, using the long syntax with `bind.create_host_path: false`.
- A restarted daemon's new socket appears inside the mounted directory, so the runtime reconnects without being recreated.
- A missing directory makes Docker refuse to start the container (`bind source path does not exist`). Nothing is created at that path. The infrastructure recreates the runtime once the directory exists (infrastructure DEP-PR-06B).
- Read-only is enough: connecting to a Unix socket needs no write access to its directory. This was verified on Docker 27 with SELinux enforcing and `label=disable` (SEC-01).
- Stage A also sets `network_mode: none`. The daemon is reached over the socket and the healthcheck over loopback, so the runtime needs no network until activation.

**2. One execution probe, used for readiness, claiming and admission.** `ExecutionHealth` checks the worker daemon every `execution.readiness.probe_seconds` (default 5 s). It runs the same `verify_daemon` the workers use, against the same provider, and so checks the same engine-id binding.
- Its state is `ready`, `unavailable` (cannot reach the daemon or parse its answer), `mismatch` (another engine id, or a mode other than the declared one) or `unchecked`.
- A verdict older than `max_age_seconds` (default 30 s) counts as `unavailable`. A hung or dead probe thread can never leave the runtime ready.
- `/ready` returns 503 unless the store is usable and execution is `ready`. Its body reports the execution state, daemon id, mode and detail. The compose healthcheck probes `/ready`.
- `/health` stays 200 while the process is alive. An outage makes the runtime unready, not dead, so restarting it gains nothing.
- Workers claim no task while execution is not `ready`. Queued tasks wait without using attempts.
- The intake refuses new `task.requested` deliveries with reason `execution_unavailable: ...` instead of queueing work that cannot run. The refusal comes after the `accept_tasks` check, so a closed intake reports itself first. Task ids make resubmission idempotent.
- `crowsnest-runtime status` probes the daemon, reports `execution`, and exits 1 when it is not ready.
- Metrics: `crowsnest_runtime_execution_state{state=...}` and `crowsnest_runtime_attempts_deferred_total`.
- **Recovery is automatic for an outage, and manual for a different daemon.** When the same daemon comes back, the next probe reports `ready` and work resumes. A `mismatch` stays until an operator checks the daemon and restarts the runtime (ADR-47, unchanged).

**3. Interrupted work is classified by the runtime's own checks, never by command output.** The agent controls a command's stdout, stderr and exit status. It can print exactly what the Docker CLI prints when the daemon is down. So the backend inspects the worker container itself:
- **Before sending a command,** it reads the container's state. If the worker is gone or stopped, it raises `WorkerLost`: the command was certainly not sent. If the daemon is unreachable, it raises `DaemonUnavailable`.
- **After a non-zero exit,** it inspects again. If the container is gone, stopped, has a different start time, or cannot be inspected, it raises `WorkerInterrupted`, a `ToolOutcomeUnknown`. Otherwise the result is an ordinary failed command, whatever its output says.
- Only the Docker CLI's own failures on management calls (`info`, `inspect`, `run`, `ps`, `rm`) are classified by stderr. The agent's commands never reach those calls.

**4. Infrastructure unavailability defers an attempt; it does not fail it.** `DaemonUnavailable`, `DaemonMismatch` and `WorkerLost` are `EnvironmentUnavailable`: the work certainly did not start. Raised while provisioning, by a tool call or by a check, they end the attempt as **deferred**.
- The loop records the tool call as `FAILED` with "not executed: ...", emits an internal `attempt.deferred` event, and raises `AttemptDeferred`.
- The service returns the task to the queue under its lease fence (`TaskStore.defer`), with `status_reason: execution_unavailable`.
- **The attempt is refunded only for a confirmed outage.** On a deferral the service probes the daemon again. If the daemon is unavailable or mismatched, the attempt is not counted. If the daemon is healthy, the attempt counts: the task's own workers keep dying (a broken image, say). At `max_attempts` the task pauses as `execution_unavailable_repeatedly` for a person, so a deferral can never loop.
- The task resumes from its last checkpoint when execution is ready again. A tool call settled as "not executed" is safe for the agent to repeat.
- A deferral is internal. It is not published to Backbone, and no director sees a failure.

**5. An interrupted command is never repeated automatically.** `WorkerInterrupted` follows the existing uncertain-outcome path (ADR-38):
- the action is recorded `UNKNOWN`;
- the task pauses with `uncertain_side_effect`;
- a human resolves it.

The runtime never re-runs it on a new worker. An interrupted *check* is different: checks have no external effects. It defers the attempt, and the check runs again on a fresh worker.

**6. Engine id is identification, not authentication (SEC-03).** `docker info` reports the engine id, a value stored in the daemon's data root. Binding to it detects an *accidental* change: a reinstalled or replaced daemon, a different `DOCKER_HOST`, or a socket left pointing at another daemon. It is not a cryptographic proof of identity.
- Anyone who can write that file, or run a daemon on the socket path, can present any id. That means the runtime user itself, or root.
- Docker offers no authentication over Unix sockets. The protection against a malicious daemon is therefore the socket's location: a 0700 directory owned by the runtime user, inside that user's 0700 runtime directory.
- Root, or code running as the runtime user, is inside the trust boundary. The isolated workers are not: they have no access to the socket.
- The register entry SEC-03 is reworded to say this.

## Consequences
- After a daemon crash, restart or host reboot, the runtime recovers with no root intervention and no container recreation. The exception is a host reboot in which the runtime starts before the user's daemon has created the socket directory. Then the container does not start, and the infrastructure watchdog starts it once the directory exists (DEP-PR-06B).
- During an outage, no task is admitted or claimed, and running attempts defer without using attempts. Only commands genuinely interrupted mid-flight become human decisions.
- The infrastructure must create the socket directory, start the daemon with `-H unix://%t/crowsnest-docker/docker.sock`, and supply `RUNTIME_DOCKER_SOCKET_DIR` in place of `RUNTIME_DOCKER_SOCKET`. A release with this ADR does not deploy on the old infrastructure: compose refuses the missing variable.
- Each failing command now costs one more `docker inspect`, and every command one more before it is sent. That is a few milliseconds against a 60 s command budget.

## Addendum, 2026-12-30: the worker daemon has no network (ansible-infra-Crows-Nest#238, #239)
`WorkerSpec` fixes `network: none` for every worker. But the daemon itself had a network: `slirp4netns`, and in rootless Docker's default detach-netns mode, `dockerd` and any `--network host` container sit in the host's network namespace. The runtime holds the socket, so a compromised runtime could start a networked worker (SEC-04). The infrastructure closes this with two layers:
- **Structural:** the rootless daemon runs rootlesskit `--net=none`, with no port driver, no detached netns and no extra flags.
- **Independent:** a root-owned nft rule drops all IP output of the runtime's uid and its subordinate ids. The rule does not depend on the daemon's configuration, which the runtime's own uid can rewrite.

The daemon therefore never pulls or builds. The infrastructure builds the worker image on the rootful daemon and loads it into the worker daemon. The runtime is unchanged: it never pulled or built. The runtime container's own Backbone connectivity (ADR-49) goes through the rootful daemon's bridge as forwarded traffic, and the rule does not touch it.

## Evidence
- Unit tests: `tests/test_daemon_lifecycle.py`.
    - Readiness transitions, including a stale verdict.
    - Admission and claiming gates.
    - Deferral and automatic resumption.
    - "Not sent" against "interrupted" classification, including forged daemon errors in command output.
    - A `serve` process against a fake `docker` CLI going down, coming back, being replaced and recovering.
- Real-daemon tests: `tests/test_docker_integration.py`. A worker killed mid-command is `WorkerInterrupted`. A removed worker receives no command. Forged daemon errors are ordinary failures. These run on rootful and rootless daemons.
- Real-daemon lifecycle check: `tools/daemon_lifecycle_check.py`. It runs the actual `deploy/compose.yaml` on a rootful daemon against a rootless worker daemon and covers:
    - startup;
    - SIGKILL crash, which leaves a stale socket file;
    - restart;
    - replacement by another daemon;
    - a missing socket directory;
    - runtime-before-daemon reboot ordering.
