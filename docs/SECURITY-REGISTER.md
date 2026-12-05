# Security register

Accepted deviations from the default hardening, and known residual risks. Each entry is a human decision with a review point. Engineering agents add entries; only the platform owner approves them.

| Id | Item | Decision | Approved | Review | Controls that remain |
|---|---|---|---|---|---|
| SEC-01 | SELinux label disabled (`label=disable`) on the Agent Runtime container (ADR-47) | Needed so the container can connect to its own user's rootless Docker socket. The Agent Runtime container only; SELinux stays enforcing on the host. | Platform owner, 2026-12-05 | Before Stage B, and whenever a targeted SELinux policy module becomes practical | Non-root user; read-only root filesystem; all capabilities dropped; no new privileges; no published ports; no shared network; only the rootless socket mounted, never the rootful one |
| SEC-02 | Workers run as container root on the rootless daemon (ADR-47) | Container uid 0 is the unprivileged `agent-runtime` user on the host. Workers never run as root on a rootful daemon: the runtime refuses a misdeclared daemon, and `WorkerSpec` refuses uid or gid 0 unless rootless. | Platform owner, 2026-12-05 | Before Stage B | All capabilities dropped; no new privileges; read-only root; no network; no IPC; CPU, memory and pids limits; seccomp |
| SEC-03 | Residual: window between daemon verification and `docker run` (ADR-47) | Accepted as residual. The daemon is verified, and bound by engine id, immediately before each worker. The socket sits in the runtime user's private 0700 runtime directory. | Platform owner, 2026-12-05 (with decision 3) | When Docker offers daemon authentication over Unix sockets | Verification before every worker; engine id binding; mode check; fail-closed on any doubt |
