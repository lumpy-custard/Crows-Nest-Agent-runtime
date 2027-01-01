# ADR-47: Production deployment with a rootless worker daemon and staged activation

**Date:** 2026-12-05

**Status:** Accepted 2026-12-05 by the platform owner; deployment work package DEP-PR-05. Extends ADR-36 (isolated workers) and ADR-42 (pilot packaging). The SELinux exception and container root in rootless workers are approved and recorded in the [security register](../SECURITY-REGISTER.md) (SEC-01, SEC-02) for review.

## Context
The runtime is to be installed on the existing Crows Nest production host by `ansible-infra-Crows-Nest`, using its governed manifest, pinned releases, certification attestations and Vault conventions. The platform owner decided:
- the runtime runs under Docker Compose like every other service;
- its workers run on a dedicated rootless Docker daemon;
- the shared rootful socket is never exposed to it;
- installation is kept separate from activation.

Testing against a real rootless daemon found three problems.

1. **Workers could not write their own workspaces.** ADR-42 named rootless Docker as the supported worker daemon, but the suite had only ever run against a rootful one. On a rootless daemon, 7 of the 15 Docker tests failed.
    - Workers ran as the runtime's uid, for example `--user 1000:1000`.
    - A rootless daemon maps container uid *n* to a subordinate host uid, not to the runtime's own uid.
    - The task workspaces the runtime creates (mode 0700, owned by the runtime user) were therefore not writable by the worker.
2. **An unreachable daemon looked rootful.** `docker info` prints `null` and can exit 0 when it cannot reach the daemon.
3. **SELinux blocks the socket.** On an SELinux host, a confined container (`container_t`) cannot connect to the socket of a user's rootless daemon.

## Decision
**1. The worker daemon is declared and verified.** The operator declares the daemon in `execution.daemon: rootful | rootless` (default `rootful`).
- **Verification.** Before the first worker, the runtime asks the daemon what it is (`docker info`). If the daemon is not as declared, nothing runs:
    - declared `rootless` but the daemon is rootful: refused, because workers would be root on the host;
    - declared `rootful` but the daemon is rootless: refused, because workers could not write their workspaces.
- **Fail closed.** A daemon that cannot be reached, or whose answer cannot be parsed, is never taken for a rootful one.
- **Checked before every worker, never cached.** The daemon is asked again immediately before each agent worker and each check worker is created, after reaping and input capture. An unavailable daemon starts nothing, even after earlier successful checks; when the same daemon comes back, work resumes.
- **Bound to the verified daemon.** The first daemon verified as declared binds the runtime process, by its engine id (`docker info` `.ID`, which persists across daemon restarts). A different id later starts no worker until an operator has checked the daemon and restarted the runtime. That covers a replaced daemon, and a socket now redirected to another daemon. If the other daemon is rootful, or of the wrong mode, the mode check refuses it anyway. A daemon that does not report an id runs nothing.
- **Residual window.** The time between the last check and `docker run` is a single CLI round trip on the same socket path. Closing it entirely would need the daemon to authenticate itself to the runtime, which Docker does not offer over a Unix socket. The socket lives in the `agent-runtime` user's private runtime directory (`/run/user/<uid>`, mode 0700), so only that user or root could swap it.
- **Worker user.**
    - **Rootless daemon.** Workers run as container root (`0:0`), which the daemon maps to the runtime's own unprivileged host user. `execution.user` cannot be combined with `rootless`.
    - **Rootful daemon.** Workers run as a non-root user, as before.
- **Hardening is unchanged:** read-only root, all capabilities dropped, no new privileges, no network, no IPC, resource limits.
- **Defence in depth.** `WorkerSpec` itself refuses uid or gid 0 unless the spec is marked rootless. In that case it accepts only `0:0`.
- **Invariant, tested on both daemons.** Whatever a worker writes belongs to the runtime's own host user, never to host root.

**2. Production compose topology.** `deploy/compose.yaml` is the production compose file the infrastructure deploys and builds.
- **Two daemons.**
    - The shared rootful daemon runs the runtime container.
    - Only the runtime user's rootless socket (`RUNTIME_DOCKER_SOCKET`) is mounted into it. The shared rootful socket never is.
- **Same paths inside and out.** The state directory `/var/lib/crowsnest/services/agent-runtime/var` has the same path in the container and on the host, because the rootless daemon bind-mounts workspaces by host path.
- **Configuration comes from the release.** `deploy/production/` is mounted read-only. Configuration changes therefore come only from a reviewed, pinned release.
- **Container hardening.** The container is non-root (the `agent-runtime` user), read-only, has all capabilities dropped and no new privileges. It publishes no ports and joins no shared network.
- **SELinux exception.** The runtime container runs with `label=disable`, because a confined container cannot connect to the rootless daemon's socket. The daemon it drives is unprivileged, and the container keeps every other restriction.

  Alternatives:
    - **A targeted SELinux policy module.** It would grant `container_t` `connectto` on the user daemon, which is broader than this one container.
    - **Running the runtime on the host under systemd (ADR-42).** That would depart from the compose decision.

  Approved 2026-12-05 for the Agent Runtime container only (SEC-01). SELinux stays enforcing on the host, and every other container control stays.

**3. Installation is separate from activation.** The Stage A configuration (`deploy/production/runtime.yaml`) grants nothing:
- **No agents or endpoints:** no agent definitions, no model endpoint, no credentials.
- **No integrations:** no Backbone publisher, no Broker or Librarian capabilities.
- **Policy ceiling `read`.**
- **Intake refuses new tasks.** `integration.intake.accept_tasks: false` refuses every new task before anything is queued, and no director is mapped. Health, readiness and metrics stay up.

Each later stage (B to E) is a new reviewed release of that configuration, never an operational toggle.

## Consequences
- **Host requirements for the rootless daemon** (infrastructure work):
    - a dedicated system user with subordinate ids;
    - lingering;
    - delegation of the `cpu`, `cpuset`, `io`, `memory` and `pids` controllers, which workers' CPU limits need;
    - a network driver for RootlessKit (`slirp4netns` or `pasta`, even though workers have no network);
    - the worker image built on that daemon.
- **Wider test coverage.** The Docker suite now runs against either daemon (`DOCKER_HOST`) and passes on both.
- **Acceptance scripts.** Harnesses that run `docker compose config` on `deploy/compose.yaml` must supply `RUNTIME_UID`, `RUNTIME_GID` and `RUNTIME_DOCKER_SOCKET`. The variables `RUNTIME_INTAKE_BIND` and `XDG_RUNTIME_DIR` are gone.
- **Lost SELinux confinement.** The runtime container is not SELinux-confined (see Decision 2; SEC-01).
- **Monitoring.** The platform owner withdrew the Prometheus, Grafana and Alertmanager decision on 2026-12-05: a custom Crows Nest Monitoring Service is being built in a separate workstream. This deployment installs no monitoring stack. The runtime keeps its standard endpoints, which that service can consume like any other: `/health`, `/ready`, and `/metrics` in the Prometheus text exposition format. It also keeps `crowsnest-runtime status --json` and its JSON logs.
- **Still unverified on the host.** SELinux behaviour on the production host (Rocky Linux 9) has not been checked. The topology was verified on an SELinux-enforcing Fedora host.
- **Checked on Rocky Linux 9, 2026-12-28** ([pre-Stage-B review](../security-reviews/2026-12-28-pre-stage-b.md)). On the production package versions, with the rootful daemon's SELinux support **on**, a confined `container_t` container is refused the rootless socket and `label=disable` restores access, as decided above. The production daemons, however, run **without** SELinux support, so every container runs as `spc_t` and `label=disable` changes nothing today (ansible-infra-Crows-Nest#229). The review also measured a confined alternative to `label=disable`: a socket directory labelled `container_file_t` with the runtime container's fixed MCS categories, plus one rule (`container_t` may `connectto` `container_runtime_t`). It works and keeps other containers out. This is for the owner to decide before Stage C.
- **Owner decisions, 2026-12-29.** Effective SELinux confinement of worker containers is a mandatory prerequisite for Stage C. The work is split into ansible-infra-Crows-Nest#231 (Agent Runtime: workers and the runtime container) and #232 (existing platform containers, not a stage prerequisite). On 2026-12-30 the owner recorded SEC-01 and SEC-02 as conditional security acceptances for connectivity-only Stage B, not extending to Stage C or live task execution, and approved the SEC-03 clarification ([decision record](../security-reviews/2026-12-29-owner-decision-pack.md)).

## Amendment (DEP-PR-01B, proposed 2026-12-14): dedicated runtime host
The platform owner provisioned a dedicated VM for the runtime: `crowsnest-runtime`, 192.168.1.53 (moved to 192.168.45.53, VLAN 45, on 2026-12-31: ansible-infra-Crows-Nest#243), Rocky Linux 9.9, 2 vCPU, 4 GiB, SELinux enforcing, cgroup v2. The runtime is installed there instead of on the platform host (`crowsnest-prod`, 192.168.1.36, moved to 192.168.45.36 on 2027-01-01: ansible-infra-Crows-Nest#246). The infrastructure (ansible-infra-Crows-Nest DEP-PR-01B) handles it as follows:
- **Placement.** Each component is placed on one host in a governed host manifest. A host deploys only its own components, and the runtime can never be deployed on the platform host.
- **Vault.** The runtime host has its own Vault AppRole, bound to its address, which reads only its own deploy keys.
- **Certification.** The runtime host has no Backbone checkout, so its deploy-time certification checks the governed Backbone pin instead.
- **Stage A guard.** On every run the infrastructure checks the runtime's health, its hardening, the standard endpoints and the Stage A guard: intake closed, and the Backbone boundary unreachable until Stage B.
- **Concurrency.** The approved maximum is one task at a time. The infrastructure refuses a release that accepts tasks and could run more, so production configuration moves to `max_concurrent: 1` with `--workers 1` (DEP-PR-05B) before any stage that accepts tasks.

The compose topology, the two daemons, the SELinux exception (SEC-01) and Stage A are unchanged. Every check in this ADR is re-run on the dedicated host by the privileged preflight after bootstrap.
