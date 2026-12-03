"""Standalone credential brokers (ADR-31, FR19).

In Crows Nest the broker is backed by Vault. These implementations exist for
local development and tests. Either way, secrets reach tool adapters only:
never the model, events, worker environments or task context.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from ..core.events import REDACTED
from ..core.ports import CredentialDenied, Secret


class StaticCredentialBroker:
    """Serves fixed secrets. For tests only."""

    def __init__(self, secrets: Mapping[str, str]) -> None:
        self._secrets = dict(secrets)
        self.leases: list[tuple[str, str, str]] = []

    def lease(self, credential_id: str, *, task_id: str, purpose: str) -> Secret:
        if credential_id not in self._secrets:
            raise CredentialDenied(f"credential {credential_id!r} is not available")
        self.leases.append((credential_id, task_id, purpose))
        return Secret(self._secrets[credential_id])


class EnvCredentialBroker:
    """Reads secrets from the runtime's own environment at lease time.

    ``mapping`` (from YAML) maps a credential id to an environment variable
    name. Only mapped ids can be leased; the environment is never forwarded
    to workers.
    """

    def __init__(self, mapping: Mapping[str, str]) -> None:
        self._mapping = dict(mapping)

    def lease(self, credential_id: str, *, task_id: str, purpose: str) -> Secret:
        var = self._mapping.get(credential_id)
        if var is None:
            raise CredentialDenied(f"credential {credential_id!r} is not configured")
        value = os.environ.get(var)
        if not value:
            raise CredentialDenied(f"credential {credential_id!r} is not set")
        return Secret(value)


class FileCredentialBroker:
    """Reads secrets from files rendered by Vault Agent (or the orchestrator) at lease time.

    ``mapping`` maps a credential id to a file path. Files must be regular files
    that are not readable by other users; content is read fresh on every lease so
    rotation needs no restart. Trailing newlines are stripped.
    """

    MAX_BYTES = 64 * 1024

    def __init__(self, mapping: Mapping[str, str]) -> None:
        self._mapping = dict(mapping)

    def lease(self, credential_id: str, *, task_id: str, purpose: str) -> Secret:
        import stat

        path = self._mapping.get(credential_id)
        if path is None:
            raise CredentialDenied(f"credential {credential_id!r} is not configured")
        try:
            info = os.stat(path, follow_symlinks=True)
        except OSError:
            raise CredentialDenied(f"credential {credential_id!r} is not available") from None
        if not stat.S_ISREG(info.st_mode):
            raise CredentialDenied(f"credential {credential_id!r} is not a regular file")
        if info.st_mode & stat.S_IROTH or info.st_mode & stat.S_IWOTH:
            raise CredentialDenied(f"credential {credential_id!r} file is accessible to others")
        if info.st_size > self.MAX_BYTES:
            raise CredentialDenied(f"credential {credential_id!r} file is too large")
        try:
            with open(path, encoding="utf-8") as fh:
                value = fh.read(self.MAX_BYTES).rstrip("\r\n")
        except (OSError, UnicodeDecodeError):
            raise CredentialDenied(f"credential {credential_id!r} cannot be read") from None
        if not value:
            raise CredentialDenied(f"credential {credential_id!r} is empty")
        return Secret(value)


class ChainedCredentialBroker:
    """Routes each credential id to the broker that holds it."""

    def __init__(self, routes: Mapping[str, Any]) -> None:
        self._routes = dict(routes)

    def lease(self, credential_id: str, *, task_id: str, purpose: str) -> Secret:
        broker = self._routes.get(credential_id)
        if broker is None:
            raise CredentialDenied(f"credential {credential_id!r} is not configured")
        return broker.lease(credential_id, task_id=task_id, purpose=purpose)


def scrub(value: Any, secret: str) -> Any:
    """Remove every occurrence of ``secret`` from ``value`` (deeply)."""
    if isinstance(value, str):
        return value.replace(secret, REDACTED)
    if isinstance(value, dict):
        return {scrub(k, secret): scrub(v, secret) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [scrub(v, secret) for v in value]
    if isinstance(value, bytes):
        return scrub(value.decode("utf-8", errors="replace"), secret)
    if isinstance(value, int | float | bool) or value is None:
        return value
    # Unknown objects could stringify the secret later; refuse to pass them through.
    return scrub(str(value), secret)
