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
     "params": {...},                       # from the task contract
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
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.ports import CheckRun, CheckUnavailable, ValidationEnvironment

PROTOCOL = 1
MAX_FINDINGS = 50
MAX_FINDING_CHARS = 500


class CheckRegistryError(ValueError):
    pass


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
