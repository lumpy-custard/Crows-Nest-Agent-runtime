# SEC-06: per-workload model authorisation (design proposal, 2026-12-31)

**Status:** proposal for the Backbone owners. It is a dependency raised by the Agent Runtime, not a change made from this repository. AGENTS.md forbids modifying the Backbone or the LLM Gateway to make the runtime work. **Owner decision 2026-12-31 (recorded):** SEC-06 is a platform security issue and a mandatory Stage C prerequisite.

## The issue, as verified
Verified against Backbone c26b8da (the production pin) on 2026-12-31, with the real `services/boundary-ingress/app.py`, synthetic certificates and a recording stand-in for each upstream:
- **Routing.** The boundary ingress maps each exposed route to an upstream:
  - Broker `/v1/authorize`;
  - API `/v1/events`, `/v1/traces` and `/v1/agent-jobs*`;
  - identity rotation;
  - capability gateway `/services/<service>/...`;
  - LLM Gateway `/model/v1/models` and `/model/v1/chat/completions`.
- **Forwarding.** The ingress forwards any request whose client certificate chains to its client CA and carries exactly one URI SAN matching `spiffe://crowsnest.local/(agent|service)/<name>`. It attaches an HMAC ingress assertion (identity, certificate fingerprint, method, path, body digest, time).
- **Every upstream except the LLM Gateway checks again:**
  - **Broker** (`service_auth.asserted_mtls_workload`): verifies the assertion, then requires an **active enrolment** for the SPIFFE ID and fingerprint (`EnrollmentAuthority.authenticate_peer`), otherwise 401 or 403.
  - **Capability gateway:** verifies the assertion, then requires a **Broker decision token** (`cn1.` HMAC, workload-bound, at most 300 s) whose workload matches the caller and the invocation body.
  - **API** (events, traces, agent jobs): verifies the assertion and the enrolment the same way.
- **The LLM Gateway** (`services/llm-gateway/app/main.py`) has no authentication dependency at all. `/v1/models` and `/v1/chat/completions` serve any request the ingress forwards.
- **Consequence:** holding a workload-PKI certificate with any routable SAN is enough to use the models. Registry status, enrolment and Broker policy play no part. The test reproduced this: a synthetic `service/synthetic-control` certificate was forwarded to the model upstream.

## Related observation: events and task claims over mTLS (same root cause)
The API authenticates mTLS callers properly, with the assertion and an active enrolment. `authenticated_service` then gives **every** enrolled mTLS workload the same fixed rights: publish `agent.*`, `capability.invoked` and `security.denied`, and claim agent jobs as `agent_id_for_service(service)` (Backbone c26b8da `services/crowsnest-api/app/service_auth.py`, `main.py`). The registry's per-service publish and subscribe patterns apply only to the legacy Vault-bearer path. Per-workload authorisation of event publication and job claims is therefore part of SEC-06 too, and part of the Stage C prerequisite. The design below applies: Broker policy per principal, checked by the API for the event type and the job claim.

## Goal
Model access, event publication and job claims must follow the same rule as capability invocation. That rule is a declared workload, a current cryptographic enrolment, and an explicit Broker decision for the specific model use, all checked outside the model and the caller. The default is deny.

## Proposed design (consistent with the Backbone governance architecture)
1. **Authenticate at the LLM Gateway as the other upstreams do.**
   - Verify the ingress assertion with the shared assertion key: the same code path as `service_auth.asserted_mtls_workload`, factored into a shared package rather than copied.
   - Resolve the active enrolment for (SPIFFE ID, fingerprint) through the read-only API database role.
   - Refuse requests that lack an assertion: 401. This closes direct access from other containers on the gateway's network too, not only access through the ingress.
2. **Authorise each model call with a Broker decision.**
   - **New capability family:** `model.list` and `model.invoke`, with per-workload policy in the governed Broker policy (`broker.principals` in the production manifest, compiled into `broker/policy-v1.yaml`).
   - **Policy fields:** allowed model ids or aliases, maximum tokens per call, a rate or budget, and the trace requirement.
   - **The caller:** obtains a decision from `/v1/authorize` (already exposed and authenticated) and presents `X-Crows-Broker-Authorization` and `X-Crows-Broker-Decision-ID`. The ingress already forwards both headers.
   - **The gateway:** verifies the token as `capability-gateway/app.py` `verify_token` does: signature, `v`, workload id equal to the asserted workload, lifetime at most 300 s. It also binds the request body to the decision: the model requested must be in the decision's allowed set, and `max_tokens` must be at most the decision's limit.
3. **Registry semantics.**
   - **Enrolment status:** registry `enrolled` stays an administrative state; trust needs a current enrolment record (as `workload-identity.md` already says).
   - **Workload state:** a `suspended` or `revoked` workload is refused at the gateway.
   - **Interim ingress hardening:** an optional defence in depth is for the ingress to refuse routable identities with no active enrolment. This is a cheap interim step, and it doesn't replace authorisation in the gateway.
4. **Audit.**
   - **Per call:** the gateway records workload id, decision id, trace id, model, token counts and outcome, with no prompt or response content.
   - **Per refusal:** each refusal is logged with its reason.
5. **Migration without breaking current users** (Penny / the Interface Agent):
   - **Observe:** first ship in report-only mode, logging what would be refused.
   - **Enrol:** give each current model consumer its own principal and policy.
   - **Enforce:** then switch to enforcement.
   - **Verify:** a platform owner verifies there are no refusals of legitimate callers before enforcement.
6. **Tests the Backbone should own:**
   - **Refusals:**
     - a routable certificate without enrolment: 401/403;
     - an enrolled workload without a decision: 403;
     - a decision for another workload: 403;
     - an expired or forged token: 401;
     - a model outside the decision: 403;
     - `max_tokens` above the decision: 403;
     - a suspended workload: 403;
     - a direct call without an ingress assertion: 401.
   - **Positive controls:** an enrolled workload with a valid decision passes, and the Stage B connectivity identity is still refused at the ingress.

## What this means for the Agent Runtime
- **Stage B:** unchanged. The connectivity identity is outside the ingress pattern. All 23 exposed route probes answer 401, unexposed paths answer 404, and no upstream is contacted (2026-12-31 evidence, below).
- **Stage C prerequisite:** the runtime gets a routable identity only after the Backbone enforces this design, or an equivalent the Backbone owners choose, for model routes. Its use of models must then go through Broker decisions issued under its own policy. Until then, no Stage C activation is prepared that gives the runtime a routable SAN.
- **Other Stage C prerequisites stay mandatory:** effective SELinux confinement of workers (ansible-infra-Crows-Nest#231) and worker credential isolation (SEC-05 Stage C gate).

## Evidence (2026-12-31, synthetic)
Real boundary ingress code: Backbone c26b8da `services/boundary-ingress/app.py`, blob a66637b. Clients sent all 25 route probes: models ×2, Broker, events, traces, identity rotation, task admission ×12 (agent jobs, claim, fan-out, results, heartbeat, complete, fail, cancel), capabilities ×5 methods, and unexposed paths ×2.

| Client certificate | Exposed routes | Unexposed | Upstream contacts |
|---|---|---|---|
| `stage-b-connectivity/agent-runtime` (the runtime's Stage B identity) | 23 × 401 | 2 × 404 | **0** |
| `service/synthetic-control` (positive control, routable) | 23 × 200, forwarded | 2 × 404 | 23 |
| both SANs on one certificate | 23 × 200, forwarded as `service/agent-runtime` | 2 × 404 | 23 |

The third row shows why the agent-runtime PKI role is load-bearing. It allows exactly one URI SAN, the connectivity identity (`allowed_uri_sans`, no CSR SANs, client flag only; ansible-infra-Crows-Nest#240). With a second, routable SAN, the certificate would be forwarded.

Evidence files are kept outside the repository: `~/crowsnest-work/stage-b/ix7/`.
