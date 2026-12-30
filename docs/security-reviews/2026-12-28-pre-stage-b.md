# Security register review before Stage B: SEC-01, SEC-02, SEC-03

**Date:** 2026-12-28. **Prepared by:** engineering (Claude). **Decision:** the platform owner's. Each entry's outcome below is a recommendation until the owner records it in the security register.

**Why now.** SEC-01, SEC-02 and SEC-03 each name "Before Stage B" as their review point. On 2026-12-28 the platform owner decided:
- **Stage B is Backbone connectivity only.** The runtime container joins one approved network and must reach the Backbone boundary.
- **Admission stays closed.** No task is admitted and no worker runs.
- Controlled task admission and agent execution are **Stage C**.

Each entry is therefore reviewed for two things: what Stage B changes, and what must be settled before Stage C.

**Method.** The checks were read from the code at v0.9.0 (`3747aba`). Production facts are read-only observations of crowsnest-runtime and crowsnest-prod. Behaviour was measured on the synthetic Rocky Linux 9.9 test VM, which runs the same docker-ce 29.10.2, container-selinux 2.250.0 and selinux-policy-targeted 38.1.86 as production, SELinux enforcing, with the Agent Runtime 0.9.0 image. Nothing in production was changed.

---

## Finding F0, which changes SEC-01's premise: no container on either host is SELinux-confined

Read-only, on both production hosts (2026-12-28):
- `/etc/docker/daemon.json` has no `selinux-enabled`, and dockerd runs with no SELinux flag. docker-ce's default is **off**.
- So every container process runs as **`spc_t`**, which is unconfined:
  - crowsnest-runtime: the Agent Runtime container;
  - crowsnest-prod: all platform containers (postgres, uvicorn, python), 30 processes.
- The host itself is enforcing. Only container labelling is absent.
- The rootless worker daemon also has no SELinux support (`SecurityOptions` without `name=selinux`). On the VM a worker container runs as **`container_runtime_t:s0-s0:c0.c1023`**, which is unconfined.

Consequences for the register:
- SEC-01's `label=disable` is currently a **no-op**. Without it the container would still be `spc_t`.
- The statement "SELinux stays enforcing on the host, and every other container control stays" is true for the host and false for container confinement, which no container has.
- ADR-47 recorded that the claim "a confined container cannot connect to the rootless socket" was verified only on Fedora. It is now verified on Rocky 9 (below).

This is raised for the infrastructure as ansible-infra-Crows-Nest#229. Enabling SELinux support on crowsnest-prod is a platform change outside this runtime's authority, and is **not** a Stage B prerequisite.

---

## SEC-01: `label=disable` on the Agent Runtime container

### Measurements (test VM, the runtime image run exactly as compose runs it)
The container ran with uid 993, read-only, `cap_drop ALL`, `no-new-privileges`, `network none`, and the socket **directory** bind-mounted read-only and never relabelled. It requested `/_ping` and `/info` from the rootless daemon.

| # | Rootful daemon | Container label | Socket directory label | Extra policy | Result |
|---|---|---|---|---|---|
| 1 | SELinux off (as production) | default, which is `spc_t` | `user_tmp_t:s0` | none | **works**, 0 denials: unconfined |
| 2 | SELinux off | `label=disable`, which is `spc_t` | `user_tmp_t:s0` | none | works, 0 denials: identical to 1 |
| 3 | SELinux on | default, `container_t:s0:cA,cB` | `user_tmp_t:s0` | none | **refused** (EACCES on the directory; hidden by a `dontaudit`, so no AVC) |
| 4 | SELinux on | `label=disable`, `spc_t` | `user_tmp_t:s0` | none | works: the ADR-47 design |
| 5 | SELinux on | `container_t:s0:c700,c701` | `container_file_t:s0:c700,c701` | none | directory and socket file reachable; **`connectto` denied** (`container_t` → `container_runtime_t` `unix_stream_socket`; 1 AVC) |
| 6 | SELinux on | `container_t:s0:c700,c701` | `container_file_t:s0:c700,c701` | **one rule:** `allow container_t container_runtime_t:unix_stream_socket connectto;` | **works, 0 denials, container confined** |
| 6a | as 6 | `container_t`, random categories | as 6 | as 6 | refused (MCS) |
| 6b | as 6 | `container_t:s0:c800,c801` | as 6 | as 6 | refused (MCS) |
| 6c | as 6 | `container_t`, given the **rootful** socket (`container_var_run_t`) | — | as 6 | refused: the rule does not open the rootful daemon |

After the rootless daemon restarted, the new socket inherited the directory's `container_file_t:s0:c700,c701` label. The VM was restored after the measurements: original `daemon.json`, module removed, labels restored.

### Stage B delta
- **Stage B changes one of SEC-01's listed controls.** "No shared network" no longer holds: the container joins one network to reach Backbone. With the container unconfined (`spc_t`), the network attachment is now guarded only by:
  - the container's own hardening (non-root, read-only, no capabilities, no new privileges, no published ports);
  - the infrastructure's stage guards (ansible-infra-Crows-Nest PR #228). Those require exactly the approved network, Backbone reachable, and Vault unreachable from the container on every run.
- Without a network, an unconfined container had almost nothing to reach. With one, SELinux confinement is worth more.

### Options
| Option | What changes | Confinement | Cost and risk |
|---|---|---|---|
| **A: keep as is** | nothing | none (`spc_t`) | The register must be corrected (F0); Stage B rests on the controls above |
| **B: labelled socket plus one rule** (measurement 6) | Runtime host's rootful daemon gets `selinux-enabled: true`. The runtime container gets a fixed level (`label=level:s0:cX,cY`) instead of `label=disable`. The socket directory is labelled `container_file_t:s0:cX,cY` at every daemon start (infrastructure). A one-rule policy module is added | **`container_t`**, MCS-isolated | Infra work: label the directory, restarted at each boot, and the module's lifecycle. The rule lets any `container_t` connect to a `container_runtime_t` socket **whose file it may already write**, and MCS keeps every other container away from this socket (6a, 6b). Enabling SELinux on the runtime host's daemon affects only the runtime container, the host's only container. Needs VM acceptance plus a reboot test |
| **C: run the runtime on the host under systemd** (ADR-42) | Leave compose | systemd sandboxing, no container | Departs from the compose decision; large change |

### Recommendation
- **Stage B: Option A**, with the register corrected. Stage B admits no work and runs no worker. Its new exposure (one network) is constrained by the SB-1 guards, and every path to the policy gate is closed.
- **Before Stage C: decide on Option B.** Measurement 6 shows it works on the production stack. It turns SEC-01 from a standing exception into confinement that rests on one narrow rule plus MCS isolation. Engineering can prepare it as an infrastructure PR plus a runtime release change, with VM acceptance including a reboot.
- **Review point:** before Stage C, or earlier if the owner prefers Option B for Stage B itself.

---

## SEC-02: workers run as container root on the rootless daemon

### Checked
- **User namespace.** Container uid 0 maps to the unprivileged `agent-runtime` user. The runtime refuses a misdeclared daemon (ADR-47/48), and `WorkerSpec` refuses uid or gid 0 unless the daemon is rootless (`execution/environment.py`).
- **Hardening flags on every worker** (`execution/docker.py`, `HARDENING_FLAGS` and `build_run_args`):
  - `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, `--ipc=none`, `--init`;
  - `--network` from the spec (none), CPU, memory (swap equal to memory), pids and tmpfs limits (`noexec,nosuid,nodev`);
  - Docker's built-in seccomp profile (`name=seccomp,profile=builtin` on the rootless daemon).
- **New fact (F0).** Workers are **not SELinux-confined**: `container_runtime_t` with the full MCS range. SEC-02 did not mention SELinux, and it should.

### Stage B delta
None. In Stage B admission is closed (enforced by the runtime's configuration and by the infrastructure's stage guard), so no worker runs. SEC-02's risk is untouched until Stage C.

### Recommendation
- **Stage B:** re-affirm, and add F0 to the register entry ("workers are not SELinux-confined").
- **Before Stage C (blocking):** decide on worker SELinux confinement. Options:
  - SELinux support on the **rootless** daemon (`selinux-enabled` in the user's `daemon.json`), so workers run as `container_t` with per-container categories;
  - or record the absence of confinement as an explicit residual, with the reasons.

  Measure first on the VM, as above, with the worker image and the Docker suite (`make test-docker` with `DOCKER_HOST` set to the rootless daemon).
- **Review point:** before Stage C.

---

## SEC-03: the worker daemon is identified, not authenticated

### Checked
- The engine-id binding, the mode check, verification before every worker and the continuous readiness probe are all present at v0.9.0 (ADR-48).
- In production the socket directory is `agent-runtime` 0700 (infra health check, every run), mounted read-only, and never created by Docker (`create_host_path: false`).
- Stage A operational acceptance on 2026-12-27 showed the binding survive a daemon crash and a reboot: daemon id `6dda9669…` was unchanged.

### Stage B delta
- The network attachment does not change the trust in the socket: the socket is local, and its directory is unchanged.
- No worker runs in Stage B, so the residual window between verification and `docker run` is never exercised.
- If Option B of SEC-01 is adopted, the socket directory's label becomes an **additional** control. Only the runtime container's MCS categories may open it.

### Recommendation
- **Stage B:** re-affirm as residual.
- **Approve the DEP-PR-06 clarification**, which is still marked "pending approval". It is accurate: the engine id identifies, it does not authenticate, and the protection is the socket's location.
- **Review point:** before Stage C, and when Docker offers daemon authentication over Unix sockets.

---

## Summary for the owner's decision

| Entry | Stage B | Before Stage C |
|---|---|---|
| SEC-01 | Keep `label=disable` (no-op today, F0); correct the register; Stage B relies on the SB-1 network guards | Decide on Option B (confined `container_t`, MCS-labelled socket, one-rule module), measured working |
| SEC-02 | Re-affirm (no workers in Stage B); add "workers not SELinux-confined" | **Blocking:** decide on worker SELinux confinement (rootless `selinux-enabled`), measured first |
| SEC-03 | Re-affirm; approve the DEP-PR-06 clarification | Re-review; add the socket label as a control if SEC-01 Option B is adopted |
| F0 (infra #229) | Not a Stage B prerequisite | Owner to decide whether crowsnest-prod's platform containers should be confined (a platform change) |
