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
     "shared": {"<workspace id>": "/shared/<workspace id>"}}

Output on stdout, exit code 0::

    {"passed": true|false, "findings": ["...", ...]}

Anything else (non-zero exit, timeout, invalid output) means the check could not
give a verdict, and validation fails closed.

Parameters (ADR-44). The operator declares the parameters each check accepts and
the bounds on them. A task may only choose values within those bounds: it can
select inputs and tighten a bound, never loosen what the operator set. A check
that declares no parameters accepts none. ``resolve_params`` applies the rules
when the task is admitted.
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

from ..core.ports import CheckRun, CheckUnavailable, ValidationEnvironment

PROTOCOL = 1
MAX_FINDINGS = 50
MAX_FINDING_CHARS = 500


class CheckRegistryError(ValueError):
    pass


class CheckParamsError(ValueError):
    """Task parameters for a check break the operator's rules (ADR-44)."""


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

    def __post_init__(self) -> None:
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


def parse_verdict(check: CheckSpec, stdout: str) -> tuple[bool, tuple[str, ...]]:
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
    return data["passed"], findings


def run_check(
    env: ValidationEnvironment,
    check: CheckSpec,
    *,
    task_id: str,
    params: dict[str, Any],
    deliverables: dict[str, Any],
    shared: list[str],
    cycle: int,
) -> tuple[bool, tuple[str, ...]]:
    check.verify()  # tampering after registration stops the run
    payload = {
        "protocol": PROTOCOL,
        "check": {"id": check.id, "version": check.version},
        "task_id": task_id,
        "params": params,
        "deliverables": deliverables,
        "shared": {w: f"/shared/{w}" for w in shared},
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
        )
    )
    if res.timed_out:
        raise CheckUnavailable(f"check {check.id} timed out")
    if res.exit_code != 0:
        tail = " ".join(res.stderr.split())[-300:]
        raise CheckUnavailable(f"check {check.id} exited with {res.exit_code}: {tail}")
    return parse_verdict(check, res.stdout)
