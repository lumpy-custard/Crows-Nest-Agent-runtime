# Release and rollback procedure

**Status:** Approved by the platform owner, 2026-12-03 (Phase 6 exit gate, ADR-42).

## Versioning
- **One semantic version, kept equal everywhere** (enforced by `tests/test_release.py`):
    - `pyproject.toml` and `crowsnest_runtime.__version__`;
    - `service.yaml` `metadata.version`;
    - the top heading of `CHANGELOG.md`;
    - the runtime image tag `crowsnest-agent-runtime:<version>` in `deploy/compose.yaml`;
    - the production worker image `crowsnest-runtime-worker:<version>` in `deploy/production/runtime.yaml`. Never `:latest` in production: another build could replace it.
- **Base images are pinned by digest** in `docker/*.Dockerfile` (`FROM image:tag@sha256:<index digest>`, enforced by the same test).
    - Update the pins deliberately, in a release: `docker buildx imagetools inspect <image:tag> --format '{{json .Manifest.Digest}}'`.
    - Note the old and new digests in the changelog.
- **Release tags are immutable.** `v<version>` is an annotated tag on the merge commit, created by the approver (not by an engineering agent).
    - Never moved, deleted or reused. A broken release is fixed by a new patch version.
    - Where the host allows it, protect `v*` tags against update and deletion (GitHub tag rulesets).
- **Infrastructure pins the commit SHA,** not the tag. The certification attestation records that SHA. The tag is the human-readable name, and the release check confirms `git rev-parse v<version>^{commit}` equals the pinned SHA.
- A release that adds a database migration says so under **Schema** in the changelog. Migrations are forward-only.

## Preparing a release (engineering)
1. All changes are merged to `main` through reviewed pull requests.
2. On a clean checkout of the release commit, these all pass:
   - `make lint test`
   - `make test-docker`
   - `make certify` (Backbone `tools/test-service` against a pinned Backbone reference)
   - `make load-profile`, compared with the previous release (no SLO regression)
3. In the release pull request:
   - set the version in every place listed under Versioning;
   - make the changelog's top heading that version;
   - run `make test` (`tests/test_release.py` fails on any mismatch).
4. Build the images, `make worker-image runtime-image`, and record their digests in the release notes.
5. After approval and merge, the **approver** tags the merge commit and pushes the tag:

   ```
   git fetch origin && git checkout <merge-sha>
   git tag -a v<version> -m "Agent Runtime <version>"
   git push origin v<version>
   ```

   Then date the changelog heading in the next pull request. Infrastructure then pins `<merge-sha>` and regenerates the certification attestation for it.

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
   - **from Stage C (admission open):** one synthetic task completes end to end (submit from the director's test path, or `crowsnest-runtime submit` with a synthetic contract), and `publish_lag_events` returns to 0;
   - **in Stages A and B (admission closed),** neither is possible. Instead, `crowsnest-runtime status` shows no tasks, a delivery is refused (`accept_tasks: false`), and, in Stage B, `/ready` shows `backbone.state` `connected` (RUNBOOK section 0, with its limitation).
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
Stop the runtime: `systemctl stop agent-runtime` or `docker compose stop`. On the production host, first create `/etc/crowsnest/agent-runtime-watchdog.hold` and stop `crowsnest-ansible-pull.timer` and `.path`. Otherwise the infrastructure watchdog (ADR-48) and ansible-pull start the runtime again (see ansible-infra `docs/production-hosts.md`). Nothing is lost. Queued and paused tasks wait in the database, and Backbone holds and retries deliveries. To stop new work only, release a configuration with `integration.intake.accept_tasks: false` (in Stages A and B it already is). There is no environment switch for this.
