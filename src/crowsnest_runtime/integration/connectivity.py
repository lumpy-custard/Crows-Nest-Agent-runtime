"""Backbone connectivity: is the Backbone boundary reachable, and does it accept us? (ADR-49)

Stage B is connectivity only: the runtime reaches the Backbone boundary and
nothing else changes. Admission stays closed, so there is no event to publish
and no delivery to receive. This check shows that the transport works, in both
directions of mutual TLS, without asking Backbone to do anything:

1. a TCP connection to the configured endpoint (never a redirect, never another
   address);
2. a TLS handshake that verifies the server against the configured CA and name
   and presents the runtime's client certificate;
3. a short wait for the server's verdict on that certificate. With TLS 1.3 the
   server checks the client certificate after the client has finished its side
   of the handshake, so a refusal arrives as an alert on the first read. Silence
   for ``settle_seconds`` means the certificate was accepted;
4. the connection is closed. No HTTP request is ever sent, so nothing reaches a
   Backbone service and nothing is logged there as a call.

States:

* ``connected``: mutual TLS completed and the server did not refuse us;
* ``rejected``: TLS failed: the server's certificate or name is not trusted, or
  the server refused the runtime's certificate;
* ``unreachable``: no TCP connection, a timeout, a peer that is not a TLS
  service, or a connection closed during the handshake without a TLS alert;
* ``misconfigured``: the runtime's own CA file, certificate or key could not be
  loaded (for example, not rendered yet);
* ``unchecked``: no probe has completed yet.

The CA file, certificate and key are read again for every probe, so a
certificate rotated by Vault Agent is picked up without a restart.

The result is reported in ``/ready`` (as a detail) and ``/metrics``. It does
**not** decide readiness: the runtime's readiness is about its own store and
worker daemon, and a Backbone outage must not make the container unhealthy and
restarted (ADR-49, Stage B criterion B-7).
"""

from __future__ import annotations

import logging
import socket
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from .http import EndpointConfig, client_ssl_context

log = logging.getLogger(__name__)

# OpenSSL reasons for a peer that does not speak TLS at all (an SSH banner, plain
# HTTP): nothing to do with authentication.
NOT_TLS = frozenset(
    {"WRONG_VERSION_NUMBER", "HTTP_REQUEST", "UNKNOWN_PROTOCOL", "PACKET_LENGTH_TOO_LONG",
     "RECORD_LAYER_FAILURE", "UNEXPECTED_RECORD", "WRONG_SSL_VERSION"}
)  # fmt: skip


def _not_tls(exc: ssl.SSLError) -> bool:
    if exc.reason in NOT_TLS:
        return True
    # Some OpenSSL builds give no reason code, only the message.
    text = str(exc).lower()
    return any(r.lower().replace("_", " ") in text for r in NOT_TLS)


State = Literal["connected", "rejected", "unreachable", "misconfigured", "unchecked"]


class ConnectivityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    probe_seconds: float = Field(default=60, ge=5, le=3_600)
    timeout_seconds: float = Field(default=5, gt=0, le=60)
    # How long to wait after the handshake for the server to refuse the client
    # certificate (TLS 1.3 sends that refusal after the client's Finished).
    settle_seconds: float = Field(default=2, gt=0, le=30)


@dataclass(frozen=True)
class ConnectivityStatus:
    state: State
    detail: str = ""
    endpoint: str = ""
    checked_at: str | None = None
    since: str | None = None

    @property
    def connected(self) -> bool:
        return self.state == "connected"

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "detail": self.detail,
            "endpoint": self.endpoint,
            "checked_at": self.checked_at,
            "since": self.since,
        }


def require_mutual_tls(endpoint: EndpointConfig) -> None:
    """Refuse an endpoint that would not authenticate both sides."""
    if urlsplit(endpoint.base_url).scheme != "https":
        raise ValueError("the Backbone connectivity check needs an https endpoint")
    if not endpoint.ca_file:
        raise ValueError("the Backbone connectivity check needs ca_file (the Backbone CA)")
    if not (endpoint.client_cert_file and endpoint.client_key_file):
        raise ValueError(
            "the Backbone connectivity check needs client_cert_file and client_key_file "
            "(mutual TLS)"
        )


class BackboneConnectivity:
    """Probes the Backbone boundary periodically and keeps the latest verdict."""

    def __init__(
        self,
        endpoint: EndpointConfig,
        config: ConnectivityConfig,
        *,
        connect: Callable[..., socket.socket] = socket.create_connection,
        context: Callable[[], ssl.SSLContext] | None = None,
    ) -> None:
        require_mutual_tls(endpoint)
        parts = urlsplit(endpoint.base_url)
        self._host = parts.hostname or ""
        self._port = parts.port or 443
        self._name = endpoint.server_hostname or self._host
        self._config = config
        self._connect = connect
        self._context = context or (lambda: client_ssl_context(endpoint))
        self.endpoint = f"{self._host}:{self._port}"
        self._lock = threading.Lock()
        self._status = ConnectivityStatus(
            state="unchecked", detail="not probed yet", endpoint=self.endpoint
        )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.transitions = 0

    # ------------------------------------------------------------------ probing

    def _check(self) -> tuple[State, str]:
        cfg = self._config
        try:
            context = self._context()
        except (OSError, ssl.SSLError) as exc:
            # Never the path or the file's content: only what kind of failure.
            return "misconfigured", f"TLS material could not be loaded: {type(exc).__name__}"
        try:
            raw = self._connect((self._host, self._port), timeout=cfg.timeout_seconds)
        except OSError as exc:
            return "unreachable", f"no connection: {type(exc).__name__}: {exc}"
        tls: ssl.SSLSocket | None = None
        try:
            try:
                tls = context.wrap_socket(
                    raw, server_hostname=self._name, do_handshake_on_connect=False
                )
                tls.settimeout(cfg.timeout_seconds)
                tls.do_handshake()
            except ssl.SSLCertVerificationError as exc:
                return "rejected", f"server certificate not trusted: {exc.verify_message}"
            except ssl.SSLEOFError:
                # Closed without a TLS alert: not a TLS service, or something in
                # between dropped us. That says nothing about authentication.
                return "unreachable", "connection closed during the TLS handshake"
            except ssl.SSLError as exc:
                if _not_tls(exc):
                    return "unreachable", f"the peer is not a TLS service ({exc.reason or exc})"
                return "rejected", f"TLS handshake refused: {exc.reason or exc}"
            except OSError as exc:  # includes timeouts
                return "unreachable", f"TLS handshake failed: {type(exc).__name__}: {exc}"
            tls.settimeout(cfg.settle_seconds)
            try:
                data = tls.recv(1)
            except TimeoutError:
                return "connected", f"mutual TLS established ({tls.version()})"
            except ssl.SSLError as exc:
                return "rejected", f"server refused the client certificate: {exc.reason or exc}"
            except OSError as exc:
                return "rejected", f"server closed the connection: {type(exc).__name__}: {exc}"
            if data == b"":
                return "rejected", "server closed the connection after the handshake"
            # The server spoke first, which an HTTP server does not do. It did not
            # refuse us, so the transport works; say what happened.
            return "connected", f"mutual TLS established ({tls.version()}); server sent data"
        finally:
            (tls or raw).close()

    def probe(self) -> ConnectivityStatus:
        try:
            state, detail = self._check()
        except Exception as exc:  # noqa: BLE001 - any doubt is "unreachable"
            state, detail = "unreachable", f"{type(exc).__name__}: {exc}"
        now = datetime.now(UTC).isoformat()
        with self._lock:
            previous = self._status
            since = previous.since if previous.state == state else now
            status = ConnectivityStatus(
                state=state,
                detail=detail[:300],
                endpoint=self.endpoint,
                checked_at=now,
                since=since,
            )
            self._status = status
            changed = previous.state != state
            if changed:
                self.transitions += 1
        if changed:
            level = logging.INFO if state == "connected" else logging.WARNING
            log.log(level, "backbone %s -> %s: %s", previous.state, state, detail[:200])
        return status

    def status(self) -> ConnectivityStatus:
        with self._lock:
            return self._status

    # ---------------------------------------------------------------- background

    def start(self) -> None:
        if self._thread is not None:
            return
        self.probe()
        self._thread = threading.Thread(target=self._run, daemon=True, name="backbone-check")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._config.timeout_seconds + self._config.settle_seconds)

    def _run(self) -> None:
        while not self._stop.wait(self._config.probe_seconds):
            began = time.monotonic()
            self.probe()
            log.debug("backbone probe took %.2fs", time.monotonic() - began)
