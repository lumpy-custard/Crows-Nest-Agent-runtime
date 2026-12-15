# Release and rollback procedure

**Status:** Approved by the platform owner, 2026-12-03 (Phase 6 exit gate, ADR-42).

## Versioning
- Semantic versions in `pyproject.toml`, `service.yaml` and `CHANGELOG.md`, kept equal.
- The image tag is `crowsnest-agent-runtime:<version>`. Git tag `v<version>` on the merge commit.
- A release that adds a database migration says so under **Schema** in the changelog. Migrations are forward-only.

## Preparing a release (engineering)
1. All changes are merged to `main` through reviewed pull requests.
2. On a clean checkout of the release commit, these all pass:
   - `make lint test`
   - `make test-docker`
   - `make certify` (Backbone `tools/test-service` against a pinned Backbone reference)
   - `make load-profile`, compared with the previous release (no SLO regression)
3. Set the version in the three places, move the changelog's **Unreleased** heading to the version and date, then tag.
4. Build the images, `make worker-image runtime-image`, and record their digests in the release notes.

## Approval (human)
A person other than the author approves the release notes. They confirm:
- the changelog, the schema note and the test evidence;
- any ADR whose status changes;
- any change to `service.yaml` that needs governed re-registration or new grants (requested through the governed environment manifest, never self-granted).

## Deploying
1. Announce the window to the director owners (Penny/AVA). Deliveries arriving while the runtime is stopped are retried by Backbone.
2. **Back up first:** `crowsnest-runtime backup /srv/agent-runtime/backups/pre-<version>.db`. A release that migrates the schema cannot be rolled back without this file.
3. Stop the runtime. Running attempts checkpoint.
4. Deploy the new image (`RUNTIME_VERSION=<version> docker compose up -d`) or the new package, then restart the systemd unit.
5. **Verify:**
   - `/ready` returns 200;
   - `crowsnest-runtime status` exits 0;
   - the log shows `serving:` with the expected workers and intake;
   - one synthetic task completes end to end (submit from the director's test path, or `crowsnest-runtime submit` with a synthetic contract);
   - `publish_lag_events` returns to 0.
6. Watch the alerts in [RUNBOOK.md](RUNBOOK.md) for one hour.

## Rollback
Roll back when verification fails, or when an SLO is breached because of the release.

1. Stop the runtime.
2. **If the release added no migration:** redeploy the previous image or package and start it.
3. **If the release added a migration:** the previous release refuses the newer database (`database has migrations ... that this release does not know`). Then:
   1. Keep the current database for analysis: `mv var/state/rt.db var/state/rt.db.failed-<version>`, and do the same for `-wal` and `-shm`.
   2. Restore `pre-<version>.db` as `var/state/rt.db` (RUNBOOK section 6).
   3. Deploy the previous release and start it.
   4. Tasks accepted after the upgrade are not in the restored database. Find them in the failed database (`tasks`) and ask their directors to resubmit. Task ids make resubmission idempotent.
4. Verify as in deploy step 5, and record the rollback and its cause in the changelog.

## Emergency stop
Stop the runtime: `systemctl stop agent-runtime` or `docker compose stop`. On the production host, first create `/etc/crowsnest/agent-runtime-watchdog.hold` and stop `crowsnest-ansible-pull.timer` and `.path`. Otherwise the infrastructure watchdog (ADR-48) and ansible-pull start the runtime again (see ansible-infra `docs/production-hosts.md`). Nothing is lost. Queued and paused tasks wait in the database, and Backbone holds and retries deliveries. To stop new work only, unbind the intake (`RUNTIME_INTAKE_BIND=127.0.0.1`) and restart.
