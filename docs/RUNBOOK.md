# Runtime operations runbook (pilot)

For the agent runtime running as the Crows Nest service `agent-runtime` (ADR-41, ADR-42). Commands assume `-c /srv/agent-runtime/config/runtime.yaml`. With compose, prefix them with `docker compose -f deploy/compose.yaml exec runtime crowsnest-runtime`.

## 0. Production deployment (ansible-infra-Crows-Nest, ADR-47)
In production, the infrastructure repository installs the runtime from a release pinned in its governed manifest. Do not follow section 1 by hand there.
- **Two daemons.**
    - The shared rootful daemon runs the `runtime` container from `deploy/compose.yaml`.
    - The `agent-runtime` system user's own rootless daemon runs the workers.
    - Only the rootless socket is mounted into the runtime (`RUNTIME_DOCKER_SOCKET`). Never mount the shared rootful socket.
- **Paths.**
    - State: `/var/lib/crowsnest/services/agent-runtime/var`, owned by `agent-runtime`, mode 0700. It has the same path inside the container.
    - Configuration: `deploy/production/` from the release, read-only.
- **Rootless host prerequisites:**
    - subordinate uids and gids for `agent-runtime`;
    - lingering enabled;
    - `Delegate=cpu cpuset io memory pids` for user services;
    - `slirp4netns` or `pasta`;
    - the worker image built on the rootless daemon.
- **Check the daemon.** `docker info --format '{{json .SecurityOptions}}'` (as the user) must contain `name=rootless`. The runtime checks this itself (`execution.daemon: rootless`) and runs no worker otherwise.
- **Stage A (installed, not activated).**
    - The configuration has no agents, models, credentials, publisher or capabilities.
    - The intake refuses every task (`accept_tasks: false`).
    - The container is healthy when `/ready` answers, and `crowsnest-runtime status` shows no tasks.

  Moving to Stage B or later is a new reviewed runtime release and manifest pin, never an edit on the host.
- **Commands.** In the container: `docker compose -f deploy/compose.yaml exec runtime crowsnest-runtime <command> -c /srv/agent-runtime/config/runtime.yaml`.
- **SELinux.** The container runs with `label=disable`, because a confined container cannot connect to the rootless socket. Its other restrictions remain (ADR-47; security register SEC-01). Never set SELinux to permissive on the host to work around anything.
- **"the worker Docker daemon changed since it was verified".** The runtime is bound to the first daemon it verified (its engine id), and starts no worker on another. Find out why the socket answers for a different daemon: was the user's Docker data root recreated, or was the socket redirected? Once the daemon is known to be the right one, restart the runtime container to bind to it.
- **"cannot reach the worker Docker daemon".** Check the user service with `systemctl --user -M agent-runtime@ status docker`. Work resumes by itself when the same daemon is back.
- **Monitoring.** No Prometheus, Grafana or Alertmanager is installed: a Crows Nest Monitoring Service is being built separately. Until it exists, watch `/ready`, `crowsnest-runtime status` and the JSON logs. `/metrics` stays in the standard Prometheus text format for that service to scrape.

## 1. Install (single host, manual)
1. **Create the user `agent-runtime`.** It owns these directories:
   - `/srv/agent-runtime/var`: state, results and workspaces; mode 0700.
   - `/srv/agent-runtime/backups`: mode 0700.

   Configuration, together with `agents/`, goes in `/srv/agent-runtime/config`, readable by that user only.
2. **Set up rootless Docker for that user** ([docs.docker.com/engine/security/rootless](https://docs.docker.com/engine/security/rootless/)). Then build the worker image as that user with `make worker-image`. Do not give the runtime a rootful Docker socket: that is root on the host.
3. **Have Vault Agent render secrets** into `/run/agent-runtime/secrets`, mode 0600, owned by `agent-runtime`. Reference them in `credentials:` as `{file: /run/agent-runtime/secrets/<name>}`. The runtime refuses files that other users can read.
4. **Choose a deployment:**
   - **Container:** see section 0. `deploy/compose.yaml` needs `RUNTIME_UID`/`RUNTIME_GID` (the owner of the state directory) and `RUNTIME_DOCKER_SOCKET` (that user's rootless socket). Set `execution.daemon: rootless`.
   - **Host:** install into `/opt/agent-runtime/venv` (`pip install .`), then copy `deploy/systemd/agent-runtime.service` to `/etc/systemd/system/` and `systemctl enable --now agent-runtime`.
5. **Run `crowsnest-runtime validate`.** Act on every `note:` and `warning:` before going live.
6. **Schedule the daily jobs** (systemd timers or cron, as `agent-runtime`):
   - `crowsnest-runtime backup /srv/agent-runtime/backups/rt-$(date +%F-%H%M).db`
   - `crowsnest-runtime prune --apply` (only after `retention:` is agreed; see section 5)
   - Delete backups older than the agreed backup retention.

## 2. Health and monitoring
- **Liveness:** `GET /health` → 200. **Readiness:** `GET /ready` → 200 when the store answers.
- **Metrics:** scrape `GET /metrics` every 30 s. `crowsnest-runtime status` shows the same picture; it exits 1 when attention is needed.
- **Logs:** `--log-format json`, one object per line, to the journal or Docker logs. Logs never contain secrets; if you ever see one, treat it as an incident (section 4.6).

Alerts (thresholds from [SLO.md](SLO.md)):

| Alert | Condition | Severity | Go to |
|---|---|---|---|
| Runtime down | `/health` fails 3 checks in a row | page | 4.1 |
| Queue stalled | `oldest_queued_seconds` > 300 for 10 min | page | 4.2 |
| Expired leases | `expired_leases` > 0 for 10 min | ticket | 4.2 |
| Uncertain action | `uncertain_actions` > 0 | ticket, same day | 4.3 |
| Approvals or questions waiting | `awaiting_approval + awaiting_input` > 0 for 4 h | ticket | 4.4 |
| Publishing lag | `publish_lag_events` > 100 for 10 min | page | 4.5 |
| Publish refused | `publish_failures` increases | ticket | 4.5 |
| Worker errors | `worker_errors_total` increases | ticket | 4.1 |

## 3. Routine operations
- **Stop and start:** `systemctl stop agent-runtime`, or `docker compose stop`. SIGTERM lets running attempts reach a checkpoint. A second signal exits immediately. Either way, interrupted tasks resume after their lease expires (`service.lease_seconds`, default 300 s).
- **Pause, cancel or reprioritise a task:** use `tasks`, `show <id>`, `pause`, `cancel` and `priority <id> <level>`, or the director sends `agent-runtime.task.control-requested`.
- **Approvals:** `approvals`, then `approve|deny <task> <seq> --by <you> --note "..."`, then `resume <task>`. Only people may approve. Remote approvals stay off unless delivery authentication exists (ADR-41).
- **Questions from agents:** `questions`, then `answer <task> <seq> --by <you> --text "..."`, then `resume <task>`.
- **Agent definitions:** `definitions list`, then `definitions propose|evaluate|approve|activate` (ADR-40). Only people approve and activate; agents can only propose.
- **Rotating a secret:** let Vault re-render the file. The runtime reads secret files fresh on each use, so no restart is needed. For mTLS certificates, restart the runtime after rotation.

## 4. Incidents
### 4.1 Runtime down or crashing
1. Run `systemctl status` / `docker compose ps`, then read the last 200 log lines.
2. Run `crowsnest-runtime validate`. A configuration error is the most common cause after a change.
3. If you see `database has migrations ... that this release does not know`: an older release is running against a newer database. Follow the rollback procedure in [RELEASE.md](RELEASE.md).
4. If the database is corrupt (`PRAGMA integrity_check` is not `ok`), stop the runtime and restore the latest backup (section 6). Tasks accepted since that backup are lost and must be resubmitted by their directors. Tell them which tasks.

### 4.2 Queue stalled or leases expired
- Check that workers are running (`serving: N worker(s)` in the log at start) and that `--workers` ≤ `service.max_concurrent`. Standard work can only use `max_concurrent - reserved_for_directors` slots.
- Production runs one task at a time (`max_concurrent: 1`, `--workers 1`, no director reservation). A queue that grows behind one long task is expected there; raising the limit is a reviewed configuration release and an infrastructure change (`crowsnest_agent_runtime_max_concurrent`), never an operational toggle.
- Expired leases recover by themselves when a worker claims the task again. If they persist, a worker is stuck: restart the runtime.
- Check that the model endpoint answers (`validate` checks the configuration only). Task failures that name the model point to the LLM Gateway.

### 4.3 Uncertain action outcome
The runtime could not tell whether a side effect happened. For example, a non-idempotent call timed out. The task is paused and will not retry by itself.
1. Run `show <task>` to see the action, its tool and its idempotency key.
2. Check the target system for the effect.
3. Record what you found: `resolve <task> <seq> succeeded|failed --by <you> --note "..."`. Then run `resume <task>`.

### 4.4 Approvals or questions waiting
Tell the requesting director or person. Nothing is lost by waiting: the task stays paused. If the decision no longer matters, cancel the task.

### 4.5 Backbone publishing lag or refusals
- **Lag growing:** check that Backbone is reachable, and check the mTLS certificate dates. Lag clears by itself once Backbone accepts events again, because publishing resumes from the durable cursor.
- **Refusals:** `crowsnest-runtime publish` lists refused events and the reason (usually 422, a schema mismatch). This is a runtime/Backbone contract issue: raise it with the reason. Do not edit the journal.

### 4.6 Suspected secret exposure or intake abuse
1. Rotate the credential in Vault first.
2. Bind the intake to localhost (`RUNTIME_INTAKE_BIND=127.0.0.1`) or stop the runtime.
3. Check `deliveries{outcome="rejected"}` and the inbox (`agent-runtime.request.rejected` events) for unexpected sources.
4. Preserve the database and logs (a `backup`) before pruning anything.

## 5. Retention
**Pilot decision (2026-12-03):** retention is deferred until an archive process exists. Do not configure `retention:` or schedule `prune --apply` until then; data is kept and backed up. When the archive is in place, agree the windows, record them in `retention:`, check with `prune` (dry run), then schedule `prune --apply` after the archive run.

Suggested pilot starting point, for review:

| Setting | Days | Why |
|---|---|---|
| `checkpoints_days` | 7 | Transcripts are only needed to resume, and finished tasks cannot resume. |
| `outputs_days` | 30 | Worker outputs, input snapshots (ADR-46) and result files. Snapshots are kept until the task finishes, whatever the window. |
| `events_days` | 90 | The audit journal. Keep it long enough for incident review. |
| `tasks_days` | 180 | The task record, result and action ledger. |
| `inbox_days` | 30 | Must exceed Backbone's redelivery window. |

**Input evidence (ADR-46).**
- **Where it lives.** Tasks whose checks declare authoritative inputs keep a copy of each input under `<workspace_root>/inputs/<task_id>/`, readable only by the runtime user: `manifest.json` plus `files/<workspace>/<path>`, with directories 0700 and files 0600.
- **Storage.** Disk use per task is at most `execution.input_evidence.max_total_bytes` (default 1 GiB). Per file it is the smaller of the check rule's `max_bytes` and `max_file_bytes` (default 100 MiB). The number of files is at most `max_files` (default 1000). Estimate storage as (active + retained tasks) × their input size, and watch the volume holding `workspace_root`.
- **Retention.** `prune --apply` removes snapshots and abandoned `.staging-*` directories of *finished* tasks under `outputs_days`. It never removes evidence of a queued, running or paused task. Do not delete snapshots by hand: a paused or recovering task that has lost its evidence fails closed.
- **`input_unavailable` before the agent ran.** A source was missing, unsafe (a link, a special file, empty, too large), kept changing while it was captured, or was reachable through another grant. Fix the source or the grants, then resubmit.
- **`input_unavailable` on a resumed or recovered task.** Its snapshot is missing, altered or substituted, or the task has no evidence bound to it. Treat it as an integrity incident:
  1. Keep the directory and the journal.
  2. Compare `manifest.json`'s SHA-256 with `input_evidence.manifest_sha256` in the task's latest checkpoint, and with the `inputs.captured` event.
  3. Find out who changed it.
  4. Submit a new task to validate against current sources.

  Never repair or replace a snapshot: it is evidence.
- **`validation_unavailable` with "does not match its hash".** The snapshot changed during the task. Handle it the same way.

## 6. Backup and restore
- **Back up:** `crowsnest-runtime backup <new file>`. This is safe while running and checks integrity.
- **Restore:**
  1. Stop the runtime.
  2. Move the current `var/state/rt.db*` (database, `-wal` and `-shm`) aside.
  3. Copy the backup to `var/state/rt.db`, owned by the runtime user, mode 0600.
  4. Run `crowsnest-runtime status` to check it.
  5. Start the runtime.

  Tasks that were running when the backup was taken resume after their leases expire. Deliveries received since the backup are not in the inbox, so Backbone redeliveries are accepted again. Task submission is idempotent per task id.
- Test a restore on a scratch host monthly during the pilot.
