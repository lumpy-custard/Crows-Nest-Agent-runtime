"""Fakes of Crows Nest services for integration tests.

Envelopes and trace records are validated against the real Backbone schemas
when a Backbone checkout is available (``CROWSNEST_BACKBONE_REF`` or a sibling
``Crows-Nest-Backbone`` directory), so the runtime is held to the actual
contract rather than to this file's idea of it. The checkout is only read.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def backbone_ref() -> Path | None:
    candidates = [os.environ.get("CROWSNEST_BACKBONE_REF"), ROOT.parent / "Crows-Nest-Backbone"]
    for c in candidates:
        if c and (Path(c) / "schemas" / "events" / "event-envelope-v1.schema.json").is_file():
            return Path(c)
    return None


def librarian_ref() -> Path | None:
    p = ROOT.parent / "Crows-Nest-Service-Librarian" / "contracts"
    return p if (p / "capability-invocation.schema.json").is_file() else None


def _validator(path: Path):
    from jsonschema import Draft202012Validator, FormatChecker

    return Draft202012Validator(json.loads(path.read_text()), format_checker=FormatChecker())


def schema_errors(validator, doc: Any) -> list[str]:
    return [
        f"{'/'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}"
        for e in validator.iter_errors(doc)
    ]


class _Server:
    def __init__(self, route: Callable[[str, str, dict[str, str], Any], tuple[int, Any]]) -> None:

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                status, out = route(method, self.path, dict(self.headers), body)
                data = json.dumps(out).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):  # noqa: N802
                self._handle("POST")

            def do_GET(self):  # noqa: N802
                self._handle("GET")

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._httpd.shutdown()
        self._httpd.server_close()


class FakeBackbone(_Server):
    """``POST /v1/events`` and ``/v1/traces`` with Backbone's validation and dedupe."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.traces: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self.rejected: list[tuple[int, Any]] = []
        self.fail_next: list[int] = []  # statuses to return before accepting again
        self.lock = threading.Lock()
        ref = backbone_ref()
        self.validated = ref is not None
        self._ev = _validator(ref / "schemas/events/event-envelope-v1.schema.json") if ref else None
        self._tr = _validator(ref / "schemas/traces/trace-record-v1.schema.json") if ref else None
        super().__init__(self._route)

    def _route(self, method, path, headers, body):
        with self.lock:
            self.headers.append(headers)
            if self.fail_next:
                status = self.fail_next.pop(0)
                self.rejected.append((status, body))
                return status, {"detail": "injected failure"}
            if path == "/v1/events":
                errors = schema_errors(self._ev, body) if self._ev else []
                if errors:
                    self.rejected.append((422, errors))
                    return 422, {
                        "detail": {
                            "error": "event_schema_validation_failed",
                            "validation_errors": errors,
                        }
                    }
                if body["security"]["internet_egress"] and (
                    body["security"]["contains_pii"]
                    or body["security"]["classification"] in ("confidential", "restricted")
                ):
                    return 403, {"detail": "egress policy"}
                if any(e["event_id"] == body["event_id"] for e in self.events):
                    return 409, {"detail": "event_id already exists"}
                self.events.append(body)
                return 201, {"event_id": body["event_id"]}
            if path == "/v1/traces":
                errors = schema_errors(self._tr, body) if self._tr else []
                if errors:
                    self.rejected.append((422, errors))
                    return 422, {"detail": errors}
                if any(t["trace_record_id"] == body["trace_record_id"] for t in self.traces):
                    return 409, {"detail": "exists"}
                self.traces.append(body)
                return 201, {"trace_record_id": body["trace_record_id"]}
            return 404, {"detail": "not found"}

    def types(self) -> list[str]:
        return [e["event_type"] for e in self.events]

    def of(self, event_type: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e["event_type"] == event_type]


class FakeServices(_Server):
    """A Broker (``/v1/authorize``) plus capability services (``/v1/capabilities/...``)."""

    def __init__(self, handlers: dict[str, Callable[[dict[str, Any]], tuple[int, Any]]]) -> None:
        self.handlers = handlers
        self.calls: list[tuple[str, dict[str, str], Any]] = []
        self.allow: set[str] = set(handlers)
        lib = librarian_ref()
        self._inv = _validator(lib / "capability-invocation.schema.json") if lib else None
        super().__init__(self._route)

    def _route(self, method, path, headers, body):
        self.calls.append((path, headers, body))
        if path == "/v1/authorize":
            cap = body["capability_id"]
            ok = cap in self.allow
            return 200, {
                "allowed": ok,
                "decision_id": f"dec-{len(self.calls)}",
                "reason": "allowed" if ok else "capability not granted",
                "authorization_token": "cn1.secret-broker-token" if ok else None,
            }
        prefix, suffix = "/v1/capabilities/", "/invoke"
        if path.startswith(prefix) and path.endswith(suffix):
            cap = path[len(prefix) : -len(suffix)]
            if self._inv is not None and cap.startswith("librarian."):
                errors = schema_errors(self._inv, body)
                if errors:
                    return 422, {"detail": errors}
            handler = self.handlers.get(cap)
            if handler is None:
                return 404, {"detail": "unknown capability"}
            return handler(body)
        return 404, {"detail": "not found"}
