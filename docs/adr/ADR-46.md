# ADR-46: Authoritative source integrity

**Date:** 2026-12-05

**Status:** Proposed; Phase 4.4. Remediates the Phase 4.3 acceptance finding P4.3-01 (work packages VAL-20 to VAL-27). Extends ADR-43 to ADR-45. Revised after the first Phase 4.4 implementation (PR #13): agents now work on the snapshot rather than the live source, the evidence is bound to the task in its durable state, and verdicts are bound to the input hashes.

## Context
**P4.3-01 (Critical for financial workflows).** The acceptance probe granted the agent write access to the shared workspace holding the source invoices and payments. The agent raised a payment by $100. The reference check then recomputed its expected figures from the *modified* files, because checks read the live shared workspaces. The agent's calculation and the "independent" check were both anchored to data the agent controlled.

Replaying the probe with a corrected fixture (a modified result that agrees with the modified data) on the pre-4.4 runtime completes with `validation.passed` and no findings.

A read-only grant alone is not enough. The source can also change through:
- another grant aliasing the same directory;
- another task with write access;
- an external process;
- a change between a crashed or paused attempt and its continuation.

**Principle.** An agent and its independent validators must operate on the same immutable, authoritative source evidence. Nothing that happens after the task starts can change it.

## Decision
**1. Operators declare authoritative inputs (VAL-20).** In a check's registration, a parameter can be declared an input:

```yaml
params:
  payments: {required: true, pattern: '...', input: {max_bytes: 10000000}}
```

- **Value.** It is `<workspace id>/<relative path>`. References are conservative: no absolute paths, `.` or `..`, hidden files, empty parts, backslashes or control characters.
- **Must always be supplied.** An input parameter must be `required`, `fixed` or defaulted (a configuration error otherwise), so protection cannot be switched off by leaving the input out.
- **Directors can't switch it off.** Protection is not a task parameter, and an undeclared parameter rejects the task (ADR-44).
- **Every risk class.** It applies wherever the check runs, whatever risk class the director picks: agent rules still require the check (ADR-45).

**2. Grants (VAL-20).** At admission, before any work, every input's workspace must be granted to the task, and granted `read`. A write grant, or no grant, rejects the task with `protected_input_conflict`. At capture, any *other* grant that reaches the same directory (an alias) fails the task closed with `input_unavailable`; that covers write and read grants, because either would expose the live source. Write grants to unrelated workspaces are unaffected.

**3. Capture before the agent's worker exists (VAL-21).** Provisioning a task with inputs captures them *before* the agent's worker starts. For each input the runtime:
- **Reads it itself.** It reads from the task's read-only grant, one path component at a time, without following symbolic links. It accepts only a regular, non-empty file. Special files, links and traversal are refused.
- **Bounds it by limits.** The rule's `max_bytes` and the operator's `execution.input_evidence` limits apply: `max_file_bytes`, `max_total_bytes` and `max_files`.
- **Detects changes during capture.** Identity, size and timestamps before and after the read must match the bytes read. It retries a few times, then refuses.
- **Copies the content.** It never makes a hard link to a mutable file. Copies go to `files/<workspace>/<path>` (0600 files in 0700 directories) in a staging directory.

A canonical manifest records:
- snapshot id;
- task id;
- capture time;
- per file: workspace, path, SHA-256 and size.

The staging directory is published as `inputs/<task_id>/` by one rename, only after every file was captured. A failed or interrupted capture publishes nothing. Any failure fails the task closed with `input_unavailable`, before the agent runs.

**4. Same snapshot for agent and validators (VAL-22).**
- **What the agent sees.** The agent's worker sees the snapshot read-only at `/inputs/<workspace>/<path>`. It sees the same files at `/shared/<workspace>/...`, in place of the live workspace: the live source workspace is not mounted into the agent at all.
- **What checks see.** Checks with inputs see the same snapshot at `/inputs` and no `/shared`.
- **Manifest.** The manifest is mounted into no worker.
- **Read-only.** Snapshots live outside scratch and output directories, and every mount of them is read-only.
- **Re-verified before every validation.** Before every check run, the runtime re-verifies the manifest hash and every file's hash and size. A difference means no verdict (`validation_unavailable`).
- **The reference check judges only the snapshot.** It reads only the snapshots and verifies their hashes itself.

**5. Bound to the task, durably (VAL-23).**
- **Written to durable state at once.** As soon as the evidence is captured, it is written into the task's durable state, as a checkpoint taken before the agent's first step.
- **Carried by every checkpoint.** Every later checkpoint carries it.
- **Later attempts re-verify.** Correction cycles, pause and resume, worker crashes and lease recovery all re-verify the snapshot against this binding, and reuse it. They never capture again, so they cannot silently take newer source data.
- **Damage fails closed.** A missing, altered or substituted snapshot fails the task with `input_unavailable`. That includes a whole, self-consistent replacement, because the manifest hash differs from the binding. So does a task that progressed without evidence bound to it.
- **Updated sources need a new task.** Using updated source evidence needs a new task (or revision), authorised as any task is.

**6. Audit and provenance (VAL-24).** The input evidence is recorded in:
- **The result contract.** `Result.input_evidence` holds snapshot id, task id, manifest SHA-256, capture time and files (workspace, path, SHA-256, size).
- **Checkpoints.** Each one carries `Checkpoint.input_evidence`.
- **Validation records.** Each one carries the input records with snapshot id and manifest hash. Effective check parameters, including the input selection, are recorded per check (ADR-45).
- **Events.** It appears in the `inputs.captured` / `inputs.verified` events and in `validation.passed` / `validation.failed` evidence. It also travels in the `task.completed` payload, as an additive field of the existing `agent-runtime.task.completed` event.

A check with inputs receives `input_evidence {snapshot_id, manifest_sha256}`. A `passed: true` counts only if its verdict's `checked` list confirms every input parameter with the snapshot's hash. A verdict bound to different input evidence means no verdict (`validation_unavailable`).

Events and the manifest carry ids, paths relative to workspaces, and hashes. They never carry source content or host paths.

**7. Retention and limits.**
- **Access.** Snapshots are readable only by the runtime's user.
- **Retention.** `prune` removes them under the `outputs_days` window, for finished tasks only, along with abandoned staging directories. Evidence of an active, paused or queued task is never pruned.
- **Defaults.** Default limits are 100 MiB per file, 1 GiB per task, and 1000 files. These are starting points for operators, not established requirements.

**8. Compatibility (VAL-25).**
- **No financial rules in the core.** The runtime core has none.
- **Generic.** Any specialist's check can declare inputs; the tests include a non-financial one.
- **Unchanged for checks without inputs.** Tasks whose checks declare no inputs behave as before, keeping the live read-only `/shared` view.
- **Unrelated writable workspaces still work.**
- **Backbone.** Payloads change only additively.

## Consequences
- **Narrower view of protected workspaces.** An agent sees only the declared inputs of a protected workspace, not its other files. Put other material in another workspace, or declare it as an input.
- **Separate written data.** Workflows must keep any workspace the agent writes separate from the authoritative data.
- **Check authors.** They read inputs from the protocol's `inputs` map and report `{"input", "sha256"}` in `checked`. The reference check is updated and re-pinned.
- **Disk.** Snapshots add disk use (at most `max_total_bytes` per task) until pruned.
- **New outcomes.** New rejection reason: `protected_input_conflict`. New failure reason: `input_unavailable`. New local events: `inputs.captured` and `inputs.verified` (not published to Backbone).
- **Remaining assumption.** The snapshot is as authoritative as the source at the moment the task starts. Who may write the source before then is the operator's data governance.
