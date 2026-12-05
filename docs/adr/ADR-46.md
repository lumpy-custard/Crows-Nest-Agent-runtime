# ADR-46: Validation source integrity

**Date:** 2026-12-05

**Status:** Proposed; Phase 4.4. Remediates the Phase 4.3 acceptance finding P4.3-01 (work packages VAL-20 to VAL-24). Extends ADR-43 to ADR-45.

## Context
**P4.3-01 (Critical for financial workflows).** The acceptance probe granted the agent write access to the shared workspace holding the source invoices and payments. The agent raised a payment by $100. The reference check then recomputed its expected figures from the *modified* files, because checks read the live shared workspaces. The agent's calculation and the "independent" check were both anchored to data the agent controlled.

Replaying the probe with a corrected fixture (a modified result that agrees with the modified data) on the pre-4.4 runtime completes with `validation.passed` and no findings.

The same hole has other doors besides a direct write grant:
- a second grant aliasing the same directory;
- another task with write access to the workspace;
- an external process;
- a source changed between a crashed attempt and its recovery.

**Principle.** An agent must not be able to change the authoritative evidence against which its own work is independently validated.

## Decision
**1. Operators declare authoritative inputs (VAL-20).** A check parameter can be declared an input:

```yaml
params:
  payments: {required: true, pattern: '...', input: {max_bytes: 10000000}}
```

Its value is `<workspace id>/<relative path>`. References are conservative:
- no absolute paths;
- no `.` or `..`;
- no hidden files, empty parts, backslashes or control characters.

**2. Inputs must be read-only for the task (VAL-20).** At admission, before any work is done, every input's workspace must be granted to the task, and granted `read`. A write grant, or no grant, rejects the task with `protected_input_conflict`. Write grants to *other* workspaces are unaffected.

**3. Snapshot before the agent's first step (VAL-21).** Right after the worker environment is provisioned, before planning or any model call, the runtime reads each input itself:
- from the task's read-only mount;
- one path component at a time, without following symbolic links;
- only a regular, non-empty file within `max_bytes`.

It then:
- checks that no writable grant reaches the same directory (an aliased workspace);
- copies each input to `inputs/<task_id>/` under the execution workspace root, with files at mode 0600 and the directory at 0700;
- records SHA-256 and size in a manifest, written last.

`inputs/` is never mounted into an agent worker. Any failure fails the task closed with `input_unavailable`, before the agent runs. So does an environment that cannot take snapshots.

**4. Checks judge the snapshot (VAL-21).** A check with input parameters runs with `/inputs` (the snapshots, read-only) and **without** `/shared`. Its protocol input carries `inputs: {<param>: {ref, file, sha256}}`, and its `shared` map is empty. The reference check reads only these snapshots and verifies each hash; anything else makes it refuse to judge (fail closed). Checks without input parameters keep their read-only `/shared` view, so existing non-financial checks are unaffected.

**5. Bound to the task, durable across attempts (VAL-22).**
- **Bound to the task.** The manifest binds the inputs to the task id.
- **Later attempts re-verify and reuse.** A later attempt (correction cycles share the attempt; retries and crash recovery are new attempts) re-verifies every snapshot's hash and reuses it. It never captures again.
- **No silent replacement.** A source changed, replaced or deleted mid-task, or between attempts, cannot silently become the validation input.
- **Damage fails closed.** A missing or altered snapshot, an unreadable manifest, or a different set of inputs fails the task with `input_unavailable`.
- **Interrupted capture.** A capture interrupted before its manifest was written means the agent never ran, so it is taken again.

**6. Audit (VAL-22).** Input records (`ref`, `sha256`, `bytes`, snapshot file) appear:
- in an `inputs.captured` event before the agent runs;
- in every `ValidationRecord` next to the output artifact manifest;
- in `validation.passed` / `validation.failed` evidence.

Events never carry host paths or content. `inputs.captured` is a local journal event; it is not published to Backbone.

**7. Retention and limits (VAL-22, VAL-24).**
- **Retention.** Snapshots are evidence for the outputs they validated. `prune` removes them under the `outputs_days` window, for finished tasks only. A paused or queued task keeps its snapshots for recovery.
- **Access.** Only the runtime's user can read them.
- **Size.** Each input is bounded by its rule's `max_bytes` (default 50 MB, at most 1 GB). Disk use per task is at most the sum of its inputs.
- **Shared sources.** Concurrent tasks sharing a source each keep their own snapshot.

## Consequences
- **Data stays separate.** Workflows whose results are validated against shared data must grant that data read-only, and keep any workspace the agent writes separate.
- **Operators declare inputs.** A check should declare its authoritative data as `input` parameters. Without that it keeps the live `/shared` view and has no snapshot protection.
- **Check code changes.** Checks with inputs read `/inputs/<file>` from the protocol's `inputs` map, not `/shared`. The reference check is updated and re-pinned.
- **Disk.** Snapshots add disk use under the workspace root until pruned.
- **New outcomes.** New rejection reason `protected_input_conflict`; new failure reason `input_unavailable`.
- **Remaining assumption.** The snapshot is as authoritative as the shared workspace at the moment the task starts. Who may write that workspace before the task starts is outside the runtime: it is the operator's data governance, through grants to other tasks and host permissions.
