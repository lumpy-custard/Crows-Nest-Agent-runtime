"""The Backbone connectivity check (ADR-49), against real TLS servers.

Certificates are synthetic, made here with the ``openssl`` command: a trusted CA
(the stand-in for the Backbone CA), a rogue CA nobody trusts, a server
certificate for ``backbone.test`` and client certificates from each CA.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest
from pydantic import ValidationError

from crowsnest_runtime.integration.backbone import BackboneConfig
from crowsnest_runtime.integration.connectivity import BackboneConnectivity, ConnectivityConfig
from crowsnest_runtime.integration.http import EndpointConfig
from crowsnest_runtime.integration.metrics import render

ROOT = Path(__file__).resolve().parents[1]
NAME = "backbone.test"

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")


def _openssl(*args: str, cwd: Path) -> None:
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


def _ca(d: Path, name: str) -> None:
    _openssl(
        "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
        "-keyout", f"{name}.key", "-out", f"{name}.pem", "-days", "2",
        "-subj", f"/CN=Synthetic {name}",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        cwd=d,
    )  # fmt: skip


def _leaf(d: Path, name: str, ca: str, cn: str, usage: str) -> None:
    ext = d / f"{name}.ext"
    lines = [
        "basicConstraints=critical,CA:FALSE",
        "keyUsage=critical,digitalSignature",
        f"extendedKeyUsage={usage}",
        "subjectKeyIdentifier=hash",
        "authorityKeyIdentifier=keyid,issuer",
    ]
    if usage == "serverAuth":
        lines.append(f"subjectAltName=DNS:{cn}")
    else:
        lines.append(f"subjectAltName=URI:spiffe://crowsnest.test/{cn}")
    ext.write_text("\n".join(lines) + "\n")
    _openssl(
        "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
        "-keyout", f"{name}.key", "-out", f"{name}.csr", "-subj", f"/CN={cn}",
        cwd=d,
    )  # fmt: skip
    _openssl(
        "x509", "-req", "-in", f"{name}.csr", "-CA", f"{ca}.pem", "-CAkey", f"{ca}.key",
        "-CAcreateserial", "-out", f"{name}.pem", "-days", "2", "-extfile", ext.name,
        cwd=d,
    )  # fmt: skip


@pytest.fixture(scope="module")
def pki(tmp_path_factory) -> Path:
    d = tmp_path_factory.mktemp("pki")
    _ca(d, "ca")
    _ca(d, "rogue-ca")
    _leaf(d, "server", "ca", NAME, "serverAuth")
    _leaf(d, "rogue-server", "rogue-ca", NAME, "serverAuth")
    _leaf(d, "client", "ca", "agent-runtime", "clientAuth")
    _leaf(d, "rogue-client", "rogue-ca", "agent-runtime", "clientAuth")
    for key in d.glob("*.key"):
        key.chmod(0o600)
    return d


class TLSServer:
    """A one-connection-at-a-time TLS server that requires a client certificate.

    mode ``accept`` completes the handshake and then records every byte the client
    sends until it closes; ``close`` closes straight after the handshake; ``tcp``
    accepts the TCP connection and never speaks; ``eof`` reads the client's first
    TLS message and hangs up without an alert.
    """

    def __init__(self, pki: Path, *, cert: str = "server", mode: str = "accept", tls12=False):
        self.mode = mode
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(pki / f"{cert}.pem", pki / f"{cert}.key")
        self.ctx.verify_mode = ssl.CERT_REQUIRED
        self.ctx.load_verify_locations(pki / "ca.pem")
        if tls12:
            self.ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.received: list[bytes] = []
        self.handshake_errors: list[str] = []
        self.peers: list[str] = []
        self.connections = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> TLSServer:
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._stop.set()
        self.sock.close()
        self._thread.join(5)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            with conn:
                conn.settimeout(10)
                if self.mode == "tcp":  # hold the connection, say nothing
                    self._stop.wait(10)
                    continue
                if self.mode in ("ssh", "http"):  # not a TLS service at all
                    try:
                        conn.recv(65536)
                        conn.sendall(
                            b"SSH-2.0-OpenSSH_9.6\r\n"
                            if self.mode == "ssh"
                            else b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n"
                        )
                    except OSError:
                        pass
                    continue
                if self.mode == "eof":  # read the ClientHello, then hang up
                    try:
                        conn.recv(65536)
                    except OSError:
                        pass
                    continue
                try:
                    tls = self.ctx.wrap_socket(conn, server_side=True)
                except (ssl.SSLError, OSError) as exc:
                    self.handshake_errors.append(str(exc))
                    continue
                cert = tls.getpeercert() or {}
                self.peers.append(dict(x[0] for x in cert.get("subject", ())).get("commonName"))
                if self.mode == "close":
                    tls.close()
                    continue
                data = b""
                try:
                    while chunk := tls.recv(65536):
                        data += chunk
                except OSError:
                    pass
                self.received.append(data)
                tls.close()


def endpoint(pki: Path, port: int, *, client: str = "client", **kw) -> EndpointConfig:
    return EndpointConfig(
        base_url=f"https://127.0.0.1:{port}",
        ca_file=str(pki / "ca.pem"),
        client_cert_file=str(pki / f"{client}.pem"),
        client_key_file=str(pki / f"{client}.key"),
        server_hostname=kw.pop("server_hostname", NAME),
        **kw,
    )


FAST = ConnectivityConfig(probe_seconds=5, timeout_seconds=2, settle_seconds=0.5)


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not predicate():
        time.sleep(0.05)
    return predicate()


# ----------------------------------------------------------------- the probe


def test_connected_with_mutual_tls_and_no_request_sent(pki):
    with TLSServer(pki) as server:
        check = BackboneConnectivity(endpoint(pki, server.port), FAST)
        status = check.probe()
        assert status.state == "connected", status.detail
        assert status.endpoint == f"127.0.0.1:{server.port}"
        assert _wait_for(lambda: server.received)
        # The server saw the runtime's client certificate, and not one byte of
        # application data: no HTTP request reaches Backbone.
        assert server.peers == ["agent-runtime"]
        assert server.received == [b""]


@pytest.mark.parametrize("tls12", [False, True], ids=["tls1.3", "tls1.2"])
def test_rejected_when_the_server_refuses_the_client_certificate(pki, tls12):
    with TLSServer(pki, tls12=tls12) as server:
        status = BackboneConnectivity(
            endpoint(pki, server.port, client="rogue-client"), FAST
        ).probe()
        assert status.state == "rejected", status.detail
        assert _wait_for(lambda: server.handshake_errors)
        assert server.received == []


def test_rejected_when_the_server_certificate_is_from_another_ca(pki):
    with TLSServer(pki, cert="rogue-server") as server:
        status = BackboneConnectivity(endpoint(pki, server.port), FAST).probe()
        assert status.state == "rejected"
        assert "server certificate not trusted" in status.detail
        assert server.peers == [] and server.received == []


def test_rejected_when_the_server_name_does_not_match(pki):
    with TLSServer(pki) as server:
        ep = endpoint(pki, server.port, server_hostname="other.test")
        status = BackboneConnectivity(ep, FAST).probe()
        assert status.state == "rejected"
        assert "server certificate not trusted" in status.detail


def test_rejected_when_the_server_closes_after_the_handshake(pki):
    with TLSServer(pki, mode="close") as server:
        status = BackboneConnectivity(endpoint(pki, server.port), FAST).probe()
        assert status.state == "rejected", status.detail


def test_unreachable_when_nothing_listens(pki):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    status = BackboneConnectivity(endpoint(pki, port), FAST).probe()
    assert status.state == "unreachable"
    assert "no connection" in status.detail


def test_unreachable_within_the_timeout_when_the_peer_never_speaks_tls(pki):
    with TLSServer(pki, mode="tcp") as server:
        began = time.monotonic()
        status = BackboneConnectivity(endpoint(pki, server.port), FAST).probe()
        assert status.state == "unreachable", status.detail
        assert time.monotonic() - began < FAST.timeout_seconds + 1.5


def test_unreachable_when_the_peer_hangs_up_during_the_handshake(pki):
    # No TLS alert, so no evidence about authentication either way.
    with TLSServer(pki, mode="eof") as server:
        status = BackboneConnectivity(endpoint(pki, server.port), FAST).probe()
        assert status.state == "unreachable", status.detail
        assert "closed during the TLS handshake" in status.detail


def test_misconfigured_when_tls_material_is_missing_and_recovers_when_rendered(pki, tmp_path):
    """Vault Agent may render the files after the runtime starts, and rotates them."""
    d = tmp_path / "secrets"
    d.mkdir()
    ep = EndpointConfig(
        base_url="https://127.0.0.1:1",
        ca_file=str(d / "ca.pem"),
        client_cert_file=str(d / "client.pem"),
        client_key_file=str(d / "client.key"),
        server_hostname=NAME,
    )
    with TLSServer(pki) as server:
        ep = ep.model_copy(update={"base_url": f"https://127.0.0.1:{server.port}"})
        check = BackboneConnectivity(ep, FAST)  # does not fail at start-up
        status = check.probe()
        assert status.state == "misconfigured"
        assert str(d) not in status.detail and "FileNotFoundError" in status.detail
        assert server.connections == 0  # nothing sent without our own material
        for name in ("ca.pem", "client.pem", "client.key"):
            shutil.copy(pki / name, d / name)
        assert check.probe().state == "connected"
        # Rotated to a certificate the server does not trust: picked up at once.
        shutil.copy(pki / "rogue-client.pem", d / "client.pem")
        shutil.copy(pki / "rogue-client.key", d / "client.key")
        assert check.probe().state == "rejected"


@pytest.mark.parametrize("mode", ["ssh", "http"])
def test_unreachable_when_the_peer_is_not_a_tls_service(pki, mode):
    with TLSServer(pki, mode=mode) as server:
        status = BackboneConnectivity(endpoint(pki, server.port), FAST).probe()
        assert status.state == "unreachable", status.detail
        assert "not a TLS service" in status.detail


def test_connects_only_to_the_configured_address(pki):
    seen = []

    def connect(address, timeout):
        seen.append((address, timeout))
        raise OSError("refused by test")

    BackboneConnectivity(endpoint(pki, 4443), FAST, connect=connect).probe()
    assert seen == [(("127.0.0.1", 4443), FAST.timeout_seconds)]


def test_transitions_are_counted_and_since_is_kept(pki):
    with TLSServer(pki) as server:
        check = BackboneConnectivity(endpoint(pki, server.port), FAST)
        first = check.probe()
        second = check.probe()
        assert first.state == second.state == "connected"
        assert second.since == first.since
        assert check.transitions == 1
    third = check.probe()
    assert third.state == "unreachable"
    assert third.since != first.since and check.transitions == 2


def test_metrics_report_one_series_per_state(pki):
    with TLSServer(pki) as server:
        status = BackboneConnectivity(endpoint(pki, server.port), FAST).probe()
    stats = {
        "tasks": {},
        "oldest_queued_seconds": 0,
        "expired_leases": 0,
        "awaiting_approval": 0,
        "awaiting_input": 0,
        "uncertain_actions": 0,
        "publish_lag": None,
        "publish_failures": 0,
        "events": 0,
        "deliveries": {},
    }
    text = render(stats, backbone=status)
    assert 'backbone_connectivity_state{state="connected"} 1' in text
    for other in ("rejected", "unreachable", "misconfigured", "unchecked"):
        assert f'backbone_connectivity_state{{state="{other}"}} 0' in text
    assert "backbone_connectivity_state" not in render(stats)


# ------------------------------------------------------------- configuration


def test_connectivity_requires_mutual_tls(pki):
    base = {"ca_file": str(pki / "ca.pem")}
    client = {
        "client_cert_file": str(pki / "client.pem"),
        "client_key_file": str(pki / "client.key"),
    }
    cases = [
        {"base_url": "http://127.0.0.1:1", **base, **client},
        {"base_url": "https://127.0.0.1:1", **client},
        {"base_url": "https://127.0.0.1:1", **base},
    ]
    for ep in cases:
        with pytest.raises(ValidationError):
            BackboneConfig(endpoint=ep, connectivity={})
    ok = BackboneConfig(
        endpoint={"base_url": "https://127.0.0.1:1", **base, **client}, connectivity={}
    )
    assert ok.connectivity == ConnectivityConfig()
    assert ok.publish is True


def test_connectivity_settings_are_bounded():
    for bad in ({"probe_seconds": 1}, {"timeout_seconds": 0}, {"settle_seconds": 31}, {"x": 1}):
        with pytest.raises(ValidationError):
            ConnectivityConfig(**bad)


# ------------------------------------------------------- serve, end to end

RUNTIME = """
agents_dir: agents
results_dir: results
service: {{store: {{path: state/rt.db}}}}
integration:
  backbone:
    endpoint:
      base_url: https://127.0.0.1:{bb}
      server_hostname: {name}
      ca_file: {pki}/ca.pem
      client_cert_file: {pki}/client.pem
      client_key_file: {pki}/client.key
    publish: false
    connectivity: {{probe_seconds: 5, timeout_seconds: 2, settle_seconds: 0.5}}
  intake:
    host: 127.0.0.1
    port: {port}
    directors: {{}}
    accept_tasks: false
    accept_remote_answers: false
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def test_serve_reports_backbone_without_gating_readiness(pki, tmp_path):
    port = _free_port()
    server = TLSServer(pki).__enter__()
    (tmp_path / "agents").mkdir()
    (tmp_path / "runtime.yaml").write_text(
        RUNTIME.format(bb=server.port, name=NAME, pki=pki, port=port)
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    proc = subprocess.Popen(
        [sys.executable, "-m", "crowsnest_runtime", "serve", "-c", "runtime.yaml"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    try:

        def ready_body():
            try:
                status, body = _get(base + "/ready")
            except OSError:
                return None
            return status, json.loads(body)

        assert _wait_for(lambda: ready_body() is not None, timeout=30)
        status, body = ready_body()
        assert status == 200 and body["status"] == "ready"
        assert body["backbone"]["state"] == "connected", body
        assert body["backbone"]["endpoint"] == f"127.0.0.1:{server.port}"
        _, metrics = _get(base + "/metrics")
        assert 'backbone_connectivity_state{state="connected"} 1' in metrics

        # Backbone goes away: reported, and readiness does not change.
        server.close()
        assert _wait_for(lambda: ready_body()[1]["backbone"]["state"] == "unreachable", timeout=15)
        status, body = ready_body()
        assert status == 200 and body["status"] == "ready"
        # Connectivity only: nothing was published and no request was sent.
        assert all(data == b"" for data in server.received)
    finally:
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=30)
    assert "backbone publishing off, backbone connected" in err, err
    assert "backbone connected -> unreachable" in err
    assert str(pki) not in err  # no certificate paths in the log


def test_validate_explains_a_connectivity_only_configuration(pki, tmp_path, capsys):
    from crowsnest_runtime.cli import main

    (tmp_path / "agents").mkdir()
    (tmp_path / "runtime.yaml").write_text(RUNTIME.format(bb=1, name=NAME, pki=pki, port=0))
    main(["validate", "-c", str(tmp_path / "runtime.yaml")])
    out = capsys.readouterr().out
    assert "Backbone connectivity only, nothing is published" in out
    assert "TLS file(s) not readable" not in out
    missing = RUNTIME.replace("{pki}/client.key", str(tmp_path / "absent.key"))
    (tmp_path / "runtime.yaml").write_text(missing.format(bb=1, name=NAME, pki=pki, port=0))
    main(["validate", "-c", str(tmp_path / "runtime.yaml")])
    out = capsys.readouterr().out
    assert "1 Backbone TLS file(s) not readable here" in out
    assert "absent.key" not in out
