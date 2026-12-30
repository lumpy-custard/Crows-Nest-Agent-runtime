# SEC-01, SEC-02, SEC-03 (and SEC-05): recommendations, residual risks and proposed owner decisions

**Date:** 2026-12-29. **Status: decided by the platform owner on 2026-12-30** (see "Decisions recorded" directly below). The proposals that follow are kept as the reasoning behind them.

## Decisions recorded, 2026-12-30 (platform owner)

| Entry | Decision | Scope and limits |
|---|---|---|
| SEC-01 | **Conditional security acceptance for connectivity-only Stage B**, with correction F0 | Holds only while admission is closed and the SB-1 network guards pass on every run. **Does not extend to Stage C or to any live task execution.** Option B is decided before Stage C (#231 item 2). |
| SEC-02 | **Conditional security acceptance for connectivity-only Stage B** (no worker runs) | **Does not extend to Stage C or to any live task execution.** Worker SELinux confinement stays a mandatory Stage C prerequisite (#231 item 1, decided 2026-12-29). |
| SEC-03 | **The DEP-PR-06 clarification is approved:** the engine id identifies the daemon and does not authenticate it | The owner asked for the transport's independent authentication to be verified. Done on 2026-12-30, read-only, on crowsnest-runtime: the rootless daemon listens only on `unix:///run/user/994/crowsnest-docker/docker.sock` (no TCP listener on the host except sshd); `/run/user/994` is `agent-runtime` 0700; a connect by another unprivileged user fails with `EACCES` before reaching the daemon; and every reconciliation asserts the socket directory's ownership (`agent_runtime_health`). The residual (R3-1, R3-2) is unchanged: root or code already running as `agent-runtime` can still present an impostor daemon. R3-3 closes when the watchdog Engine API change (infra PR #234) is in production. |

The Backbone transport of Stage B is authenticated separately, in both directions, by mutual TLS at the Backbone boundary ingress (client certificate required; the runtime verifies the server against the configured CA and name). That is part of the Stage B release and its acceptance, not of SEC-03.

**Basis:**
- the engineering review [2026-12-28-pre-stage-b.md](2026-12-28-pre-stage-b.md), with its measurements;
- the owner's decisions of 2026-12-28 and 2026-12-29:
  - Stage B is Backbone connectivity only;
  - Stage C is admission and execution;
  - effective worker SELinux confinement is a **mandatory prerequisite for Stage C**;
  - #229 is split into ansible-infra-Crows-Nest#231 (Agent Runtime) and #232 (platform containers).

**Already decided by the owner (recorded):**
- worker confinement is a Stage C prerequisite (SEC-02 below);
- the #229 split.

**Not decided:** everything marked *Proposed decision*.

---

## SEC-01: `label=disable` on the Agent Runtime container

**Recommendation.** Keep the exception for Stage B, with the register corrected. Decide the confined replacement (Option B) before Stage C.

**Residual risks in Stage B**

| # | Risk | Likelihood | Impact | Mitigation in place |
|---|---|---|---|---|
| R1-1 | The runtime container is not SELinux-confined (`spc_t`). A compromise of the runtime process is contained only by its other controls. | Low: no task is admitted, no model is called, and the only inputs are health probes and, in Stage B, Backbone deliveries the runtime refuses | High if exploited: the container user is uid `agent-runtime` with access to the rootless socket, so it can run containers as that user | Non-root, read-only, all capabilities dropped, no-new-privileges, no published ports. The rootful socket is never mounted (infra health check, every run). |
| R1-2 | The new network attachment in Stage B widens what an unconfined container can reach | Low | Medium: other hosts on the approved network | SB-1 stage guards (#228), every run: exactly one approved network; Backbone reachable; Vault and any added controls unreachable; any failure fails the run. Inventory cannot loosen them (revision 83265f8). |
| R1-3 | The register said "every other container control stays", which implied confinement that does not exist | — | Misinformed decisions | Corrected in this review (F0). |

**Proposed decision (for approval).**
> SEC-01 re-approved for Stage B with the correction that no container on crowsnest-runtime is SELinux-confined (F0). Stage B relies on the SB-1 network guards. Before Stage C the owner decides between Option B (confined `container_t` with an MCS-labelled socket directory and one `connectto` rule, measured working) and recording continued non-confinement as a residual with reasons. Tracked as ansible-infra-Crows-Nest#231, item 2. Review: before Stage C.

---

## SEC-02: workers run as container root on the rootless daemon

**Recommendation.** Re-affirm for Stage B; no worker runs. Record the owner's decision that effective worker SELinux confinement is mandatory before Stage C.

**Residual risks**

| # | Risk | Stage B | Stage C without confinement |
|---|---|---|---|
| R2-1 | A worker escape lands as uid `agent-runtime` on the host, which owns the rootless daemon, the socket and its siblings' workspaces | Not applicable: admission is closed (runtime configuration plus SB-1 config guard), so no worker exists | **High.** Agent-controlled code runs in workers. With `container_runtime_t` there is no SELinux boundary between workers, or between a worker and the runtime's state. |
| R2-2 | Kernel attack surface from inside a worker | Not applicable | Reduced by seccomp (builtin), cap-drop ALL, no-new-privileges, user namespace, no network. Not removed. |
| R2-3 | One worker reading another's files | Not applicable | Possible today via the shared uid if a worker escapes. Per-container MCS categories (`container_t`) would refuse it. |

**Proposed decision (for approval).**
> SEC-02 re-affirmed for Stage B: no worker runs. The entry adds that workers are not SELinux-confined (`container_runtime_t`, review F0). **Owner decision 2026-12-29 (recorded): effective SELinux confinement of worker containers is a mandatory prerequisite for Stage C.** Acceptance of that work (ansible-infra-Crows-Nest#231, item 1):
> - workers run as `container_t` with distinct MCS categories;
> - 0 denials across the runtime Docker suite and a reboot;
> - negative controls show a worker cannot read another worker's workspace, the runtime state or either Docker socket.
>
> Review: at Stage C readiness.

---

## SEC-03: the worker daemon is identified, not authenticated

**Recommendation.** Re-affirm as residual. Approve the DEP-PR-06 clarification that has been pending since 2026-12-17.

**Residual risks**

| # | Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|---|
| R3-1 | Anyone who can write the rootless daemon's data root, or bind its socket path (the `agent-runtime` user or root), can present the expected engine id | Low: requires that uid already | High in Stage C: the runtime would send workers to an impostor daemon. None in Stage B: no worker. | Socket directory `agent-runtime` 0700, checked every run. Mounted read-only, never created by Docker. Engine id and mode verified before every worker and by the readiness probe. Daemon id unchanged across the Stage A crash and reboot tests (`6dda9669…`). |
| R3-2 | Window between verification and `docker run` | Very low | As R3-1 | Same as R3-1. In Stage B, no worker runs. |
| R3-3 | The watchdog's tick could execute code the runtime user wrote (Docker CLI plugins via `~/.docker/config.json`) | Medium before the fix | No privilege gain (same uid, NoNewPrivileges); code runs from the system service's context | Removed by the watchdog's Engine API change (infra PR, option d of the NNP assessment), once merged. |

**Proposed decision (for approval).**
> SEC-03 re-affirmed as residual for Stage B. The DEP-PR-06 clarification is approved: the engine id identifies and does not authenticate; protection rests on the socket's location and ownership. If SEC-01 Option B is adopted, the socket directory's MCS label becomes an additional control. Review: before Stage C, and when Docker offers daemon authentication over Unix sockets.

---

## SEC-05: decision recorded, 2026-12-30

| Entry | Decision | Scope and limits |
|---|---|---|
| SEC-05 | **Conditional residual-risk acceptance for connectivity-only Stage B** (platform owner, 2026-12-30). The residual: the runtime's Backbone client key (ADR-49, ansible-infra-Crows-Nest#240) is a file of the runtime's own uid, and root in a rootless worker is that uid | Conditions: (1) **independent Backbone authorisation**: the Backbone authorises the runtime's client identity (`spiffe://crowsnest.local/service/agent-runtime`) by its own decision and policy, scoped to connectivity, before activation. A certificate from the workload PKI is authentication, not authorisation; (2) admission closed, so no worker runs; (3) SEC-04 closed and worker isolation verified on every reconcile. Lapses if any condition fails. **Does not extend to Stage C or to any live task execution.** **Mandatory Stage C security gate: workers have no access to the runtime's credentials**, shown by test. |

## Cross-cutting

| Item | Proposed decision |
|---|---|
| F0, platform containers (#232) | Not a Stage B or Stage C prerequisite. The owner schedules it as its own platform change, with a synthetic full-platform test, a window and a rollback. |
| Watchdog NNP | Kept (owner, 2026-12-28). Option d is implemented as a separate infra PR. Approve its merge after independent acceptance. |
| How acceptance is recorded | On approval, engineering updates the three register rows: Decision text as above, Approved = platform owner with date, Review = as above. Nothing is recorded before then. |

## Stage C security prerequisites (consolidated; none is in scope for Stage B)
1. Worker SELinux confinement (SEC-02, #231 item 1): **mandatory** (owner).
2. A decision on SEC-01 Option B (#231 item 2).
3. SEC-03 re-review.
4. A reviewed Stage C policy in the infra stage guards (`vars/stage_policies.yml`). Until it exists, a host set to stage C fails every run.
5. The watchdog Engine API change merged and verified in production.
6. Workers have no access to the runtime's credentials (SEC-05): **mandatory** (owner, 2026-12-30). Shown by test before Stage C.
7. Per-workload route authorisation at the Backbone boundary (SEC-06): a Backbone dependency. Until it exists, the runtime keeps its non-routable Stage B connectivity identity.
8. Infra #231 (worker SELinux confinement, item 1, and the SEC-01 Option B decision, item 2) and worker credential isolation (item 6) stay **mandatory** (owner, 2026-12-30).

## SEC-05 condition 1 and SEC-06 (prepared 2026-12-30, for the owner's decision)
SEC-05 condition 1 asks that holding a workload-PKI certificate grant nothing the Backbone has not separately authorised. In Backbone ac11465, that holds for the runtime only because of its identity (SEC-06):
- **The identity.** Its Stage B certificate carries a non-routable identity, which the PKI role restricts it to, so the boundary refuses every route. The only thing it can do is complete a handshake.
- **The authorisation.** Infra #242 records the authorisation as governed data: `workloads.agent-runtime` enrolled, exactly that identity, mTLS required, no Vault role, and no Broker principal, route or event permission.
- **What the Backbone enforces.** It does not authorise routes per workload, so the effective scope is enforced by the ingress's identity pattern, not by a Backbone policy decision.

The owner decides whether this meets condition 1 for connectivity-only Stage B.

