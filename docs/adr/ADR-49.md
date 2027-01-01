# ADR-49: Stage B topology: Backbone connectivity only

**Date:** 2026-12-30

**Status:** Proposed (release 0.10.0, Stage B roadmap phase B2). Extends ADR-47 and ADR-48. Requirements S5 and S6 of the Stage B roadmap.

## Context
The platform owner decided the stages on 2026-12-28 and 2026-12-29:
- **Stage A:** installed, not activated (ADR-47). This is in production since 2026-12-18 and was accepted on 2026-12-27.
- **Stage B:** Backbone connectivity only. Admission stays closed.
- **Stage C:** admission and execution. Effective SELinux confinement of worker containers is a mandatory prerequisite (SEC-02).

On 2026-12-30 the owner recorded SEC-01 and SEC-02 as conditional security acceptances for connectivity-only Stage B, not extending to Stage C or to live task execution.

The Stage A release has no network at all (`network_mode: none`), no Backbone configuration and no credentials. Stage B must show that the runtime can reach the Backbone boundary and that the boundary accepts it, while changing nothing else that Stage A guarantees.

Constraints:
- the Backbone boundary ingress on `crowsnest-prod` (TCP 8443) requires a client certificate. It routes only a fixed list of calls: no health or read-only call is offered to a workload;
- Backbone deliveries are not authenticated (Crows-Nest-Backbone#123, pilot decision 1). Inbound delivery is therefore not part of Stage B;
- Backbone must not be changed to make the runtime work (AGENTS.md).

## Decision
**1. One network, outbound to the Backbone boundary only.**
- The runtime container joins exactly one network, named by the infrastructure (`RUNTIME_NETWORK`).
- The network is `external`: compose never creates it. A host without the reviewed network refuses to start the container.
- The infrastructure restricts the network's egress to the Backbone boundary, TCP 8443 at one address. Any other destination is refused, including Vault (the SB-1 egress controls).
- The Backbone name is pinned to its approved address with `extra_hosts` (`BACKBONE_ADDRESS`); the runtime needs no DNS name. Its certificate name is verified (`backbone.crowsnest.local`).
- **No DNS.** On a user-defined network, Docker's embedded resolver (127.0.0.11) forwards other names to the host's resolvers, and it does so from the host, past the network's egress restriction. This was measured on the reference VM on 2026-12-30: `example.com` resolved from inside the restricted container. The container's resolver is therefore set to `RUNTIME_DNS`, a sink address in the Stage B subnet that the infrastructure reserves and that never answers. With it, no external name resolves (measured).
- No ports are published. The intake (health, readiness, metrics and the closed delivery endpoint) listens on loopback only, so nothing on the network can reach it. The compose healthcheck runs inside the container.
- No inbound delivery in Stage B (S6). Inbound delivery belongs to Stage C, with its own design and review, given Crows-Nest-Backbone#123.

**2. Mutual TLS, with material held outside the configuration.**
- The Backbone CA, the runtime's client certificate and its key are files. Vault Agent renders them on the host into a directory owned by `agent-runtime` (mode 0600 files). The directory is mounted read-only at `/run/agent-runtime/secrets`, with `create_host_path: false`.
- The configuration references them by path. They are not runtime credentials (`credentials: {}` stays empty), and they never enter the environment, a worker, an event or a log. Isolated workers mount nothing from this directory.
- The runtime verifies the server against the configured CA and name, with TLS 1.2 or later. It presents its client certificate, and the boundary refuses a connection without a trusted one.
- The material is read again for every check, so a certificate rotated by Vault Agent is used without a restart.

**3. A connectivity check that asks nothing of Backbone.** `integration.backbone.connectivity` enables `BackboneConnectivity`. Every `probe_seconds` (60 s in production) it:
1. opens a TCP connection to the configured endpoint only, never following a redirect or trying another address;
2. completes a TLS handshake that verifies the server and presents the client certificate;
3. waits `settle_seconds` for the server's verdict on that certificate. With TLS 1.3 a refusal arrives as an alert after the handshake;
4. closes the connection. **No HTTP request is sent**, so nothing reaches a Backbone service.

The states are:
- `connected`;
- `rejected`: a TLS authentication failure on either side;
- `unreachable`: no connection, a timeout, a peer that is not a TLS service, or a hang-up during the handshake without a TLS alert;
- `misconfigured`: the runtime's own TLS material could not be loaded;
- `unchecked`.

Transitions are logged once, without paths or key material. The state is in `/ready`'s body (`backbone`) and in `/metrics` (`crowsnest_runtime_backbone_connectivity_state`).

**What `connected` proves, and what it does not.** It proves the TCP path, the server's certificate and name, and that the boundary did not refuse the runtime's certificate within `settle_seconds`. It does **not** prove the boundary verified that certificate. A server that requests no client certificate, or refuses it after the settle window, also shows `connected`. In Stage B this grants and gates nothing. But "connected for 24 h" is not acceptance evidence on its own: the Stage B acceptance (B3 rehearsal, B5) also requires Backbone-side evidence that the runtime's certificate was verified (the boundary ingress's peer identity for the runtime's connections), and a negative test in which an untrusted certificate shows `rejected`.

**The check never decides readiness.** `/ready` remains about the store and the worker daemon (ADR-48). The compose healthcheck probes `/ready`, and the infrastructure watchdog restarts an unhealthy container. A Backbone outage must therefore not make the runtime unhealthy (Stage B criterion B-7, #219).

**4. Nothing is published.** `integration.backbone.publish: false` starts no publisher: no event, no trace. In Stage B there is nothing to publish anyway, because no task can be admitted. Turning publishing on is part of the Stage C release.

**5. Stage B is a release, and Stage A is the previous release.**
- 0.10.0 carries the Stage B `deploy/production/runtime.yaml` and `deploy/compose.yaml`.
- It adds no database migration. Rolling back to Stage A means pinning 0.9.0 again, in the same revert as the firewall and the stage variable (S11).

## What the infrastructure must provide (Stage B roadmap phase B3)
- The network, its egress restriction (only the boundary address, TCP 8443), and the evidence that nothing else is reachable from the container. **Docker's embedded DNS resolver is a hard B3 gate:** it must be measured from inside the container on the reference VM and shown blocked, since the runtime needs no DNS. The infrastructure supplies `RUNTIME_DNS` (a sink in the reviewed subnet, outside Docker's address allocation range) and checks the container's DNS setting.
- Backbone-side evidence that the runtime's certificate is verified, and a negative test with an untrusted certificate (see "What `connected` proves").
- `RUNTIME_NETWORK`, `BACKBONE_ADDRESS` and `RUNTIME_SECRETS_DIR` in the compose environment.
- Vault Agent templates for the three TLS files, owned by `agent-runtime`, mode 0600, in a directory that is not created by Docker.
- The boundary firewall on `crowsnest-prod` admitting `crowsnest-runtime` (#211).
- The Stage B policy of the SB-1 stage guards naming the network, and asserting this release's Backbone block: mutual TLS, `publish: false`, the approved endpoint, files under `/run/agent-runtime/secrets`, and no bearer credential.
- The governed workload enrolment of the runtime's client certificate, a decision for the owner (roadmap B4).

## Status of the B3 and B4 conditions (2026-12-30)
| Condition | Where | State |
|---|---|---|
| Network, egress restriction (only the boundary on TCP 8443), retire on rollback; a guard restores a lost or altered table and holds the bridge down meanwhile (F-2) | ansible-infra-Crows-Nest#237 | prepared; re-acceptance at the final SHA pending; not merged |
| DNS: the embedded resolver measured leaking from the host; `RUNTIME_DNS` sink; the guard checks the setting and the effect (`example.com` must not resolve, in every stage) | runtime 0.10.0, #237 | done in 0.10.0; guard in #237 |
| The runtime alone on its network | #237 | prepared |
| Backbone-side verified client certificate, and a negative test with an untrusted one | B3 rehearsal (synthetic Backbone) | rehearsed; production evidence at B5 |
| The workers have no network (a new gate, SEC-04) | ansible-infra-Crows-Nest#238, #239 | **done**: #239 merged (70934e4) and converged on crowsnest-runtime, 2026-12-30; SEC-04 closed |
| The three TLS files, `agent-runtime` 0600, in a directory not created by Docker | ansible-infra-Crows-Nest#240 (B4) | prepared (identity changed to the connectivity identity; re-acceptance at the final SHA pending), not merged; inert until Stage B and enrolment. A rotation script, not Vault Agent templates: the key is generated on the host and only a CSR goes to Vault, as for the other workloads. The files are replaced by atomic rename in a stable tmpfs directory, which the runtime re-reads |
| Workload enrolment (Vault role, the manifest's workload status) | owner, B4 | pending |
| The key is readable by the runtime's own uid (SEC-05) | owner | **accepted conditionally for connectivity-only Stage B, 2026-12-30**: needs independent Backbone authorisation of the runtime's identity before activation; workers' access to the runtime's credentials is a mandatory Stage C gate |
| Independent Backbone authorisation (SEC-05 condition 1) of the Stage B connectivity identity `spiffe://crowsnest.local/stage-b-connectivity/agent-runtime` | ansible-infra-Crows-Nest#242 (activation step P2) | prepared as a draft PR, not merged. In Backbone ac11465 the registry gates no route, and the boundary routes any `agent`/`service` identity, so the identity is deliberately non-routable (SEC-06) |
| The egress restriction's restore window (SEC-07): one default-deny layer was not continuously fail-closed. A second, independent tc default-deny layer, owned and restored by the egress guard, was implemented and rehearsed on the VM (2027-01-01: 0 forbidden connects under single-layer loss, flush, reload and reboot) | ansible-infra-Crows-Nest#237 (1ebba43, not merged) | **independent acceptance, then the owner's acceptance, before activation**; until then it is not described as continuously fail-closed |
| The Stage B identity reaches no model, Broker operation, capability, event or task route (re-verified 2026-12-31 against Backbone c26b8da: 23 × 401, 0 upstream contacts) | SEC-06 | verified; SEC-06 itself stays a mandatory Stage C prerequisite |
| The boundary firewall admits crowsnest-runtime | activation step P4 | held back; one host per step (P1 runtime Stage B with the boundary closed, P2 authorisation, P3 runtime `either`, P4 boundary, P5 runtime `open`), enforced in CI by the infra activation checker (#237) |

## Consequences
- Stage B adds one outbound path and no inbound one. The intake keeps refusing every task, as in Stage A.
- The runtime container is not SELinux-confined (SEC-01, correction F0). It now has a network. The SB-1 network guards check, on every reconciliation, that it reaches the boundary and nothing that is controlled, as SEC-01's conditional acceptance requires.
- The Backbone boundary sees a TLS connection from the runtime every 60 s, with no request. A refused certificate or an unreachable boundary is visible in `/ready` and `/metrics` without making the runtime unready.
- Inbound delivery, publishing and admission stay for Stage C, with their own reviews and the Stage C prerequisites (worker SELinux confinement, SEC-01 Option B decision, SEC-03 re-review, a Stage C policy).
