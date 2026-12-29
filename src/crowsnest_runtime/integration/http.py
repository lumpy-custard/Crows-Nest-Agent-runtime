"""JSON over HTTP to Crows Nest services (ADR-41).

Endpoints come only from operator configuration. Redirects are never followed,
responses are size-limited, and credentials (a bearer token leased from the
credential broker, or an mTLS client certificate read from files rendered by
Vault) never appear in errors, events or model context.
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..core.ports import CredentialBroker


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class EndpointConfig(_Strict):
    base_url: str = Field(min_length=1)
    # Credential id of a bearer token (Backbone's legacy service authentication).
    bearer_credential: str | None = None
    # mTLS (Crows Nest workload identity). Paths, never key material.
    ca_file: str | None = None
    client_cert_file: str | None = None
    client_key_file: str | None = None
    # Certificate name to verify when connecting by IP (e.g. backbone.crowsnest.local).
    server_hostname: str | None = None
    connect_timeout_seconds: float = Field(default=5, gt=0, le=120)
    timeout_seconds: float = Field(default=30, gt=0, le=3_600)
    max_response_bytes: int = Field(default=2_000_000, ge=1_024, le=100_000_000)

    @field_validator("base_url")
    @classmethod
    def _url(cls, v: str) -> str:
        parts = urlsplit(v)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("base_url must be an http(s) URL")
        if parts.query or parts.fragment or parts.username or parts.password:
            raise ValueError("base_url must not contain credentials, a query or a fragment")
        return v.rstrip("/")

    @field_validator("client_key_file")
    @classmethod
    def _pair(cls, v: str | None, info: Any) -> str | None:
        if (v is None) != (info.data.get("client_cert_file") is None):
            raise ValueError("client_cert_file and client_key_file go together")
        return v


def client_ssl_context(cfg: EndpointConfig) -> ssl.SSLContext:
    """TLS client context for an endpoint: verified server, TLS 1.2+, optional client cert."""
    ctx = ssl.create_default_context(cafile=cfg.ca_file)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if cfg.client_cert_file and cfg.client_key_file:
        ctx.load_cert_chain(cfg.client_cert_file, cfg.client_key_file)
    return ctx


class ServiceError(Exception):
    """A call to a Crows Nest service did not succeed."""

    def __init__(self, message: str, *, status: int | None = None, transient: bool) -> None:
        super().__init__(message)
        self.status = status
        self.transient = transient


@dataclass(frozen=True)
class JsonResponse:
    status: int
    body: Any


class JsonHttpClient:
    def __init__(
        self,
        config: EndpointConfig,
        broker: CredentialBroker | None = None,
        *,
        purpose: str = "service-call",
    ) -> None:
        if config.bearer_credential and broker is None:
            raise ValueError("a bearer credential needs a credential broker")
        self._config = config
        self._broker = broker
        self._purpose = purpose
        self._parts = urlsplit(config.base_url)
        self._ssl = self._ssl_context() if self._parts.scheme == "https" else None

    @property
    def base_url(self) -> str:
        return self._config.base_url

    def _ssl_context(self) -> ssl.SSLContext:
        return client_ssl_context(self._config)

    def post(self, path: str, body: Any, *, headers: dict[str, str] | None = None) -> JsonResponse:
        return self._request("POST", path, body, headers or {})

    def get(self, path: str, *, headers: dict[str, str] | None = None) -> JsonResponse:
        return self._request("GET", path, None, headers or {})

    def _request(self, method: str, path: str, body: Any, extra: dict[str, str]) -> JsonResponse:
        if not path.startswith("/") or "//" in path or ".." in path:
            raise ValueError(f"invalid request path {path!r}")
        cfg = self._config
        full_path = (self._parts.path or "") + quote(path, safe="/:._-~")
        headers = {"Accept": "application/json", **extra}
        payload = None
        if body is not None:
            payload = json.dumps(body, default=str).encode("utf-8")
            headers["Content-Type"] = "application/json"
        secret: str | None = None
        if cfg.bearer_credential:
            assert self._broker is not None
            secret = self._broker.lease(
                cfg.bearer_credential, task_id="service-client", purpose=self._purpose
            ).reveal()
            headers["Authorization"] = f"Bearer {secret}"
        conn: http.client.HTTPConnection
        if self._ssl is not None:
            conn = http.client.HTTPSConnection(
                self._parts.hostname,
                self._parts.port,
                timeout=cfg.connect_timeout_seconds,
                context=self._ssl,
            )
        else:
            conn = http.client.HTTPConnection(
                self._parts.hostname, self._parts.port, timeout=cfg.connect_timeout_seconds
            )
        try:
            if self._ssl is not None and cfg.server_hostname:
                # Connect to the configured address, verify the certificate's name.
                raw = socket.create_connection(
                    (self._parts.hostname, self._parts.port or 443),
                    timeout=cfg.connect_timeout_seconds,
                )
                conn.sock = self._ssl.wrap_socket(raw, server_hostname=cfg.server_hostname)
            else:
                conn.connect()
            assert conn.sock is not None
            conn.sock.settimeout(cfg.timeout_seconds)
            conn.request(method, full_path, body=payload, headers=headers)
            resp = conn.getresponse()
            data = resp.read(cfg.max_response_bytes + 1)
        except TimeoutError:
            raise ServiceError("timed out", transient=True) from None
        except ssl.SSLError as exc:
            raise ServiceError(f"TLS failure: {exc.reason}", transient=False) from None
        except (OSError, http.client.HTTPException) as exc:
            raise ServiceError(
                _scrub(f"{type(exc).__name__}: {exc}", secret), transient=True
            ) from None
        finally:
            headers.pop("Authorization", None)
            conn.close()
        if len(data) > cfg.max_response_bytes:
            raise ServiceError("response too large", status=resp.status, transient=False)
        if 300 <= resp.status < 400:
            raise ServiceError("redirects are not followed", status=resp.status, transient=False)
        try:
            parsed = json.loads(data) if data else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            parsed = _scrub(data[:300].decode("utf-8", errors="replace"), secret)
        if secret:
            parsed = _deep_scrub(parsed, secret)
        return JsonResponse(status=resp.status, body=parsed)


def _scrub(text: str, secret: str | None) -> str:
    return text.replace(secret, "[REDACTED]") if secret else text


def _deep_scrub(value: Any, secret: str) -> Any:
    from ..adapters.credentials import scrub

    return scrub(value, secret)


def raise_for_status(resp: JsonResponse, what: str) -> None:
    """Classify an unsuccessful response: 408/425/429/5xx are transient."""
    if 200 <= resp.status < 300:
        return
    detail = resp.body
    if isinstance(detail, dict):
        detail = detail.get("detail", detail)
    text = json.dumps(detail, default=str)[:300] if not isinstance(detail, str) else detail[:300]
    transient = resp.status in (408, 425, 429) or resp.status >= 500
    raise ServiceError(
        f"{what}: HTTP {resp.status}: {text}", status=resp.status, transient=transient
    )
