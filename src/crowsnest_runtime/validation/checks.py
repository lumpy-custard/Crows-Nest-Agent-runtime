"""Registered deterministic validators ("checks", ADR-43).

A check is an operator-supplied program that tests task-specific rules (business
rules, independent recalculation, cross-deliverable consistency). The generic
runtime knows nothing about the domain: it only

- registers checks from operator configuration, each with an id, a version and a
  pinned SHA-256 digest of its code directory (re-verified before every run);
- runs them in a fresh isolated worker with no network that sees only the
  captured deliverable files, the task's shared workspaces (read-only) and the
  check's own code;
- speaks a small JSON protocol over stdin/stdout.

Protocol (version 1). Input on stdin::

    {"protocol": 1,
     "check": {"id": "...", "version": 1},
     "task_id": "...",
     "params": {...},                       # task values, checked against the
                                            # operator's declared rules
     "deliverables": {
        "<name>": {"kind": "value", "value": ...},
        "<name>": {"kind": "structured", "value": <parsed JSON>,
                   "file": "/evidence/<name>/<file>", "sha256": "..."},
        "<name>": {"kind": "artifact", "media_type": "text/markdown",
                   "file": "/evidence/<name>/<file>", "sha256": "..."}},
     "shared": {"<workspace id>": "/shared/<workspace id>"},
     "inputs": {"<param>": {"ref": "<workspace>/<path>",
                            "file": "/inputs/<workspace>/<path>", "sha256": "..."}},
     "input_evidence": {"snapshot_id": "...", "manifest_sha256": "..."}}

``inputs`` (ADR-46) carries the parameters the operator declared as authoritative
inputs. They are snapshots taken before the agent ran. A check with such
parameters sees ``/inputs`` and not ``/shared`` (``shared`` is then empty), so it
always judges against the original data. ``input_evidence`` identifies the
task's input evidence manifest (absent for checks without inputs).

Output on stdout, exit code 0::

    {"passed": true|false, "findings": ["...", ...],
     "checked": [{"deliverable": "<name>", "sha256": "..."},
                 {"input": "<param>", "sha256": "..."}, ...]}

``checked`` names the deliverables and inputs the check actually examined, with
the hash of the copy it read (``sha256`` is omitted for value deliverables). It is
optional, except that a ``passed: true`` counts only if the check confirms every
deliverable its deliverable-bound parameters name (ADR-45) and every input its
input parameters name (ADR-46), each with the hash the runtime recorded.

Anything else (non-zero exit, timeout, invalid output, a pass without the
required coverage) means the check could not give a verdict, and validation
fails closed.

Parameters (ADR-44). The operator declares the parameters each check accepts and
the bounds on them. A task may only choose values within those bounds: it can
select inputs and tighten a bound, never loosen what the operator set. A check
that declares no parameters accepts none. ``resolve_params`` applies the rules
when the task is admitted.

Coverage (ADR-45). A parameter rule can say its value names a deliverable
(``deliverable``), and which kinds and media types are acceptable. At admission
that deliverable must exist in the contract, be required and be of an accepted
kind (``coverage_problems``), so a task cannot drop, weaken or downgrade what
the operator's check must examine. After the run, the check's verdict must
confirm it examined those deliverables (``verify_coverage``).

Inputs (ADR-46). A string parameter can be declared an authoritative input
(``input``): its value is ``<workspace id>/<relative path>`` in a workspace the
task grants read-only. The runtime snapshots it before the agent runs, and the
check judges against that snapshot.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from ..core.contracts import InputEvidence
from ..core.ports import CheckRun, CheckUnavailable, ValidationEnvironment

PROTOCOL = 1
MAX_FINDINGS = 50
MAX_FINDING_CHARS = 500


class CheckRegistryError(ValueError):
    pass


class CheckParamsError(ValueError):
    """Task parameters for a check break the operator's rules (ADR-44)."""


DELIVERABLE_KINDS = ("value", "artifact", "structured")
_WORKSPACE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_PATH_PART = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}$")
MAX_INPUT_BYTES = 1_000_000_000


@dataclass(frozen=True)
class InputRule:
    """The parameter names an authoritative validation input (ADR-46)."""

    max_bytes: int = 50_000_000

    def __post_init__(self) -> None:
        if not 1 <= self.max_bytes <= MAX_INPUT_BYTES:
            raise CheckRegistryError(f"input max_bytes must be between 1 and {MAX_INPUT_BYTES}")


def parse_input_ref(value: str) -> tuple[str, str]:
    """``<workspace id>/<relative path>`` -> (workspace, path), or CheckParamsError.

    Conservative on purpose: no absolute paths, no ``.`` or ``..``, no hidden files,
    no empty parts, no backslashes or control characters.
    """
    workspace, sep, path = value.partition("/")
    parts = path.split("/") if path else []
    if (
        not sep
        or not _WORKSPACE_ID.match(workspace)
        or not parts
        or len(value) > 1_024
        or not all(_PATH_PART.match(p) and p not in (".", "..") for p in parts)
    ):
        raise CheckParamsError("must be <workspace id>/<relative path> of a file")
    return workspace, path


@dataclass(frozen=True)
class DeliverableRule:
    """The parameter's value names a deliverable the check must examine (ADR-45)."""

    kinds: tuple[str, ...] = ("artifact", "structured")
    media_types: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if not self.kinds or set(self.kinds) - set(DELIVERABLE_KINDS):
            raise CheckRegistryError(f"deliverable kinds must be among {DELIVERABLE_KINDS}")


ParamType = Literal["string", "decimal", "integer", "boolean"]
MAX_PARAM_STRING = 1_000


@dataclass(frozen=True)
class ParamRule:
    """What the operator allows for one check parameter (ADR-44).

    - ``fixed``: the operator's value. A task may omit it or repeat it, never change it.
    - ``default``: used when the task omits the parameter.
    - ``minimum`` / ``maximum`` (decimal, integer): inclusive bounds. A task can
      choose a stricter value inside them, never one outside.
    - ``enum``, ``pattern`` (string, matched in full), ``max_length``.
    """

    type: ParamType = "string"
    required: bool = False
    default: Any = None
    fixed: Any = None
    enum: tuple[Any, ...] | None = None
    pattern: str | None = None
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    max_length: int = MAX_PARAM_STRING
    deliverable: DeliverableRule | None = None
    input: InputRule | None = None

    def __post_init__(self) -> None:
        if self.deliverable is not None and self.type != "string":
            raise CheckRegistryError("only a string parameter can name a deliverable")
        if self.input is not None and self.type != "string":
            raise CheckRegistryError("only a string parameter can name an input")
        if self.input is not None and self.deliverable is not None:
            raise CheckRegistryError("a parameter names a deliverable or an input, not both")
        if self.input is not None and not (
            self.required or self.fixed is not None or self.default is not None
        ):
            # Protection must not be switched off by leaving the input out.
            raise CheckRegistryError("an input parameter must be required, fixed or defaulted")
        if self.fixed is not None and self.default is not None:
            raise CheckRegistryError("a parameter cannot have both fixed and default")
        if self.type not in ("decimal", "integer") and (
            self.minimum is not None or self.maximum is not None
        ):
            raise CheckRegistryError("minimum and maximum apply to decimal and integer only")
        if self.pattern is not None:
            if self.type != "string":
                raise CheckRegistryError("pattern applies to string parameters only")
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise CheckRegistryError(f"invalid pattern: {exc}") from None
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise CheckRegistryError("minimum is greater than maximum")
        # The operator's own values must satisfy the operator's own rules.
        for label, value in (("fixed", self.fixed), ("default", self.default)):
            if value is not None:
                try:
                    self.normalise(value)
                except CheckParamsError as exc:
                    raise CheckRegistryError(f"{label} value: {exc}") from None
        if self.enum is not None:
            for value in self.enum:
                try:
                    self.normalise(value, check_enum=False)
                except CheckParamsError as exc:
                    raise CheckRegistryError(f"enum value: {exc}") from None

    def normalise(self, value: Any, *, check_enum: bool = True) -> Any:
        """Type-check and bound-check ``value``; decimals become canonical strings."""
        if self.type == "boolean":
            if not isinstance(value, bool):
                raise CheckParamsError("must be true or false")
            out: Any = value
        elif self.type == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                raise CheckParamsError("must be an integer")
            self._bounds(Decimal(value))
            out = value
        elif self.type == "decimal":
            if isinstance(value, bool) or not isinstance(value, int | float | str):
                raise CheckParamsError("must be a decimal number")
            try:
                number = Decimal(str(value).strip())
            except InvalidOperation:
                raise CheckParamsError("must be a decimal number") from None
            if not number.is_finite():
                raise CheckParamsError("must be a finite decimal number")
            self._bounds(number)
            out = format(number.normalize(), "f")
        else:
            if not isinstance(value, str):
                raise CheckParamsError("must be a string")
            if len(value) > self.max_length:
                raise CheckParamsError(f"is longer than {self.max_length} characters")
            if self.pattern is not None and re.fullmatch(self.pattern, value) is None:
                raise CheckParamsError("does not match the operator's pattern")
            if self.input is not None:
                parse_input_ref(value)
            out = value
        if check_enum and self.enum is not None:
            allowed = [self.normalise(v, check_enum=False) for v in self.enum]
            if out not in allowed:
                raise CheckParamsError(f"must be one of {allowed}")
        return out

    def _bounds(self, number: Decimal) -> None:
        if self.minimum is not None and number < self.minimum:
            raise CheckParamsError(f"is below the operator minimum {self.minimum}")
        if self.maximum is not None and number > self.maximum:
            raise CheckParamsError(f"is above the operator maximum {self.maximum}")


def resolve_params(
    check_id: str, rules: Mapping[str, ParamRule], supplied: Mapping[str, Any]
) -> dict[str, Any]:
    """The parameters a check runs with: the task's values under the operator's rules.

    Raises ``CheckParamsError`` naming every problem: an undeclared parameter, a
    value of the wrong type or outside its bounds, an attempt to change a fixed
    value, or a required parameter that is missing.
    """
    problems: list[str] = []
    out: dict[str, Any] = {}
    for name in sorted(set(supplied) - set(rules)):
        problems.append(f"{name!r} is not a parameter the operator allows for this check")
    for name, rule in sorted(rules.items()):
        if rule.fixed is not None:
            fixed = rule.normalise(rule.fixed)
            if name in supplied:
                try:
                    given = rule.normalise(supplied[name], check_enum=False)
                except CheckParamsError:
                    given = None
                if given != fixed:
                    problems.append(f"{name!r} is fixed by the operator")
                    continue
            out[name] = fixed
            continue
        if name in supplied:
            try:
                out[name] = rule.normalise(supplied[name])
            except CheckParamsError as exc:
                problems.append(f"{name!r} {exc}")
        elif rule.default is not None:
            out[name] = rule.normalise(rule.default)
        elif rule.required:
            problems.append(f"{name!r} is required")
    if problems:
        raise CheckParamsError(f"check {check_id}: " + "; ".join(problems))
    return out


def directory_digest(path: Path) -> str:
    """SHA-256 over every file (relative path, size and content) under ``path``.

    Symbolic links, special files and ``__pycache__`` directories are refused,
    because each could change what runs without changing the digested sources.
    """
    root = Path(path)
    if root.is_symlink() or not root.is_dir():
        raise CheckRegistryError(f"{root} is not a directory")
    outer = hashlib.sha256()
    entries: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for d in dirnames:
            full = Path(dirpath) / d
            if d == "__pycache__":
                raise CheckRegistryError(f"{full}: remove __pycache__ from check code")
            if full.is_symlink():
                raise CheckRegistryError(f"{full}: symbolic links are not allowed in checks")
        for f in filenames:
            full = Path(dirpath) / f
            mode = os.lstat(full).st_mode
            if not stat.S_ISREG(mode):
                raise CheckRegistryError(f"{full}: only regular files are allowed in checks")
            entries.append((full.relative_to(root).as_posix(), full))
    if not entries:
        raise CheckRegistryError(f"{root} contains no files")
    for rel, full in sorted(entries):
        data = full.read_bytes()
        outer.update(f"{rel}\0{len(data)}\0".encode())
        outer.update(hashlib.sha256(data).digest())
    return outer.hexdigest()


@dataclass(frozen=True)
class CheckSpec:
    id: str
    version: int
    digest: str
    code_dir: Path
    command: tuple[str, ...]
    description: str = ""
    image: str | None = None
    timeout_s: float = 60
    # Parameter name -> the operator's rule. Undeclared parameters are refused.
    params: Mapping[str, ParamRule] = field(default_factory=dict, hash=False)

    def resolve_params(self, supplied: Mapping[str, Any]) -> dict[str, Any]:
        return resolve_params(self.id, self.params, supplied)

    def covered_deliverables(self, params: Mapping[str, Any]) -> dict[str, DeliverableRule]:
        """Deliverable name -> rule, for every deliverable-bound parameter in use."""
        return {
            params[n]: r.deliverable
            for n, r in sorted(self.params.items())
            if r.deliverable is not None and isinstance(params.get(n), str)
        }

    def input_refs(self, params: Mapping[str, Any]) -> dict[str, tuple[str, str, int]]:
        """Parameter -> (workspace, path, max_bytes) for each authoritative input in use."""
        out = {}
        for n, r in sorted(self.params.items()):
            if r.input is not None and isinstance(params.get(n), str):
                workspace, path = parse_input_ref(params[n])
                out[n] = (workspace, path, r.input.max_bytes)
        return out

    @property
    def has_inputs(self) -> bool:
        return any(r.input is not None for r in self.params.values())

    def coverage_problems(self, params: Mapping[str, Any], deliverables: Any) -> list[str]:
        """Why the contract's deliverables cannot give this check its coverage (ADR-45).

        ``deliverables`` are the contract's ``Deliverable`` entries.
        """
        declared = {d.name: d for d in deliverables}
        problems = []
        for name, rule in self.covered_deliverables(params).items():
            d = declared.get(name)
            if d is None:
                problems.append(f"the task does not declare the deliverable {name!r}")
            elif not d.required:
                problems.append(f"the deliverable {name!r} must be required")
            elif d.kind not in rule.kinds:
                problems.append(
                    f"the deliverable {name!r} must be of kind {' or '.join(rule.kinds)}, "
                    f"not {d.kind}"
                )
            elif rule.media_types is not None and d.media_type not in rule.media_types:
                problems.append(
                    f"the deliverable {name!r} must have media type {' or '.join(rule.media_types)}"
                )
        return [f"check {self.id}: {p}" for p in problems]

    def verify(self) -> None:
        actual = directory_digest(self.code_dir)
        if actual != self.digest:
            raise CheckUnavailable(
                f"check {self.id} v{self.version}: code does not match its pinned digest "
                f"(pinned {self.digest[:12]}, found {actual[:12]})"
            )


@dataclass
class CheckRegistry:
    """The checks an operator has registered and pinned."""

    checks: dict[str, CheckSpec] = field(default_factory=dict)

    def add(self, spec: CheckSpec) -> None:
        if spec.id in self.checks:
            raise CheckRegistryError(f"check {spec.id} is registered twice")
        spec.verify()
        self.checks[spec.id] = spec

    def get(self, check_id: str) -> CheckSpec | None:
        return self.checks.get(check_id)

    def __contains__(self, check_id: object) -> bool:
        return check_id in self.checks

    def ids(self) -> list[str]:
        return sorted(self.checks)


def _finding(item: Any) -> str:
    text = item.get("message", json.dumps(item)) if isinstance(item, dict) else str(item)
    return " ".join(text.split())[:MAX_FINDING_CHARS]


@dataclass(frozen=True)
class Verdict:
    passed: bool
    findings: tuple[str, ...]
    # Deliverable name -> hash of the evidence copy the check says it examined.
    checked: Mapping[str, str | None] = field(default_factory=dict, hash=False)
    # Input parameter -> hash of the input snapshot the check says it judged against.
    checked_inputs: Mapping[str, str | None] = field(default_factory=dict, hash=False)


def _parse_checked(
    check: CheckSpec, raw: Any
) -> tuple[dict[str, str | None], dict[str, str | None]]:
    if raw is None:
        return {}, {}
    if not isinstance(raw, list):
        raise CheckUnavailable(f"check {check.id} verdict 'checked' is not a list")
    out: dict[str, str | None] = {}
    inputs: dict[str, str | None] = {}
    for item in raw[:200]:
        if not isinstance(item, dict):
            raise CheckUnavailable(f"check {check.id} verdict 'checked' entry is not an object")
        sha = item.get("sha256")
        if sha is not None and not isinstance(sha, str):
            raise CheckUnavailable(f"check {check.id} verdict 'checked' sha256 is not a string")
        if isinstance(item.get("deliverable"), str):
            out[item["deliverable"]] = sha
        elif isinstance(item.get("input"), str):
            inputs[item["input"]] = sha
        else:
            raise CheckUnavailable(
                f"check {check.id} verdict 'checked' entry names no deliverable or input"
            )
    return out, inputs


def verify_coverage(
    check: CheckSpec,
    params: Mapping[str, Any],
    deliverables: Mapping[str, Any],
    verdict: Verdict,
) -> None:
    """A pass counts only if the check examined every deliverable it must (ADR-45):
    by name, and for files the very evidence copy the runtime hashed."""
    if not verdict.passed:
        return
    for name in check.covered_deliverables(params):
        if name not in verdict.checked:
            raise CheckUnavailable(
                f"check {check.id} passed without confirming it examined {name!r}"
            )
        want = (deliverables.get(name) or {}).get("sha256")
        if want is not None and verdict.checked[name] != want:
            raise CheckUnavailable(
                f"check {check.id} examined a different {name!r} than the evidence copy"
            )


def verify_inputs(
    check: CheckSpec, given: Mapping[str, Mapping[str, Any]], verdict: Verdict
) -> None:
    """A pass counts only if the check judged against the task's input evidence
    (ADR-46): every input parameter confirmed, with the snapshot's hash."""
    if not verdict.passed:
        return
    for param, entry in given.items():
        if param not in verdict.checked_inputs:
            raise CheckUnavailable(
                f"check {check.id} passed without confirming it judged against input {param!r}"
            )
        if verdict.checked_inputs[param] != entry["sha256"]:
            raise CheckUnavailable(
                f"check {check.id} judged against a different {param!r} than the input evidence"
            )


def parse_verdict(check: CheckSpec, stdout: str) -> tuple[bool, tuple[str, ...]]:
    verdict = parse_full_verdict(check, stdout)
    return verdict.passed, verdict.findings


def parse_full_verdict(check: CheckSpec, stdout: str) -> Verdict:
    try:
        data = json.loads(stdout.strip().splitlines()[-1] if stdout.strip() else "")
    except (ValueError, IndexError):
        raise CheckUnavailable(f"check {check.id} printed no JSON verdict") from None
    if not isinstance(data, dict) or not isinstance(data.get("passed"), bool):
        raise CheckUnavailable(f"check {check.id} verdict lacks a boolean 'passed'")
    raw = data.get("findings", [])
    if not isinstance(raw, list):
        raise CheckUnavailable(f"check {check.id} verdict 'findings' is not a list")
    findings = tuple(_finding(f) for f in raw[:MAX_FINDINGS])
    if len(raw) > MAX_FINDINGS:
        findings += (f"... and {len(raw) - MAX_FINDINGS} more",)
    if not data["passed"] and not findings:
        findings = ("failed without stating a finding",)
    checked, checked_inputs = _parse_checked(check, data.get("checked"))
    return Verdict(data["passed"], findings, checked, checked_inputs)


def run_check(
    env: ValidationEnvironment,
    check: CheckSpec,
    *,
    task_id: str,
    params: dict[str, Any],
    deliverables: dict[str, Any],
    shared: list[str],
    cycle: int,
    inputs: InputEvidence | None = None,
) -> Verdict:
    """``inputs`` is the task's input evidence (ADR-46)."""
    check.verify()  # tampering after registration stops the run
    snapshot = check.has_inputs
    given: dict[str, Any] = {}
    records = {f.ref: f for f in inputs.files} if inputs is not None else {}
    for param, (workspace, path, _) in check.input_refs(params).items():
        rec = records.get(f"{workspace}/{path}")
        if rec is None:
            raise CheckUnavailable(f"check {check.id}: input {param!r} was not captured")
        given[param] = {"ref": rec.ref, "file": f"/inputs/{rec.file}", "sha256": rec.sha256}
    payload = {
        "protocol": PROTOCOL,
        "check": {"id": check.id, "version": check.version},
        "task_id": task_id,
        "params": params,
        "deliverables": deliverables,
        "shared": {} if snapshot else {w: f"/shared/{w}" for w in shared},
        "inputs": given,
    }
    if snapshot and inputs is not None:
        payload["input_evidence"] = {
            "snapshot_id": str(inputs.snapshot_id),
            "manifest_sha256": inputs.manifest_sha256,
        }
    res = env.run_check(
        CheckRun(
            check_id=check.id,
            version=check.version,
            image=check.image,
            code_dir=str(check.code_dir),
            command=check.command,
            stdin=json.dumps(payload),
            cycle=cycle,
            timeout_s=check.timeout_s,
            snapshot_inputs=snapshot,
        )
    )
    if res.timed_out:
        raise CheckUnavailable(f"check {check.id} timed out")
    if res.exit_code != 0:
        tail = " ".join(res.stderr.split())[-300:]
        raise CheckUnavailable(f"check {check.id} exited with {res.exit_code}: {tail}")
    verdict = parse_full_verdict(check, res.stdout)
    verify_coverage(check, params, deliverables, verdict)
    verify_inputs(check, given, verdict)
    return verdict
