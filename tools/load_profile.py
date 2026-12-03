#!/usr/bin/env python3
"""Load profile for the runtime service (Phase 6, ADR-42).

Runs the real ``crowsnest-runtime serve`` process against a stub model and a
fake Backbone (both on localhost, synthetic data only), submits tasks the way
Backbone delivers them, and reports intake latency, end-to-end latency,
throughput, publishing completeness and database growth.

    python3 tools/load_profile.py --tasks 200 --workers 4 --model-latency 0.2

The model's think time dominates real deployments; ``--model-latency`` stands
in for it, so the numbers describe runtime overhead and concurrency, not a
model's speed.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "src")]

from conftest import sign_off_agent_file  # noqa: E402
from crowsnest_fakes import FakeBackbone  # noqa: E402
from llm_stub import StubServer, completion  # noqa: E402

RUNTIME = """
agents_dir: agents
results_dir: results
service: {{store: {{path: state/rt.db}}, lease_seconds: 60,
          max_concurrent: {slots}, reserved_for_directors: 1}}
models:
  - ref: {{provider: gateway, name: logical-model}}
    base_url: {llm}
    expected_upstream_model: stub/model
    timeout_seconds: 30
integration:
  backbone: {{endpoint: {{base_url: {backbone}}}}}
  intake: {{port: {port}, directors: {{interface-agent-penny: penny}}}}
"""
AGENT = """
agent: {name: writer, version: 1, model: {provider: gateway, name: logical-model},
        max_side_effect: read}
"""


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    return values[min(len(values) - 1, int(round(p / 100 * (len(values) - 1))))]


def _model(body: dict) -> tuple[int, dict, dict]:
    # A plan first, then the deliverable: two model turns per task.
    asked_plan = not any(m.get("role") == "assistant" for m in body.get("messages", []))
    reply = (
        {"kind": "plan", "plan": ["write"]}
        if asked_plan
        else {"kind": "final", "deliverables": {"text": "synthetic"}}
    )
    return 200, completion(json.dumps(reply)), {}


def run(tasks: int, workers: int, latency: float, concurrency: int) -> dict:
    port = _port()
    with (
        StubServer(_model, delay=latency) as llm,
        FakeBackbone() as bb,
        tempfile.TemporaryDirectory() as tmp,
    ):
        d = Path(tmp)
        (d / "agents").mkdir()
        (d / "agents" / "writer.yaml").write_text(AGENT)
        sign_off_agent_file(d / "agents" / "writer.yaml")
        (d / "runtime.yaml").write_text(
            RUNTIME.format(llm=llm.base_url, backbone=bb.url, port=port, slots=workers + 1)
        )
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "crowsnest_runtime",
                "serve",
                "-c",
                "runtime.yaml",
                "--workers",
                str(workers),
                "--poll-seconds",
                "0.05",
            ],
            cwd=d,
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        base = f"http://127.0.0.1:{port}"
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    if urllib.request.urlopen(base + "/ready", timeout=2).status == 200:
                        break
                except OSError:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.1)

            def submit(_i: int) -> float:
                contract = {
                    "task_id": str(uuid4()),
                    "director_id": "penny",
                    "agent_definition": "writer",
                    "agent_definition_version": 1,
                    "objective": "Write a synthetic note.",
                    "deliverables": [{"name": "text"}],
                    "completion_criteria": ["A note is returned."],
                }
                body = json.dumps(
                    {
                        "event_id": str(uuid4()),
                        "event_type": "agent-runtime.task.requested",
                        "sequence_id": 1,
                        "source_service": "interface-agent-penny",
                        "classification": "internal",
                        "contains_pii": False,
                        "payload": {"contract": contract},
                        "metadata": {},
                    }
                ).encode()
                req = urllib.request.Request(
                    base + "/v1/deliveries",
                    data=body,
                    headers={"Content-Type": "application/json"},
                )
                t0 = time.perf_counter()
                with urllib.request.urlopen(req, timeout=30) as resp:
                    assert json.loads(resp.read())["outcome"] == "accepted"
                return time.perf_counter() - t0

            started = time.perf_counter()
            with ThreadPoolExecutor(concurrency) as pool:
                intake = list(pool.map(submit, range(tasks)))
            submitted = time.perf_counter() - started

            db = sqlite3.connect(f"file:{d / 'state' / 'rt.db'}?mode=ro", uri=True)
            while True:
                done = db.execute(
                    "SELECT COUNT(*) FROM tasks WHERE status IN ('completed','failed','cancelled')"
                ).fetchone()[0]
                if done >= tasks:
                    break
                if time.perf_counter() - started > 600:
                    raise RuntimeError(f"only {done}/{tasks} finished in 600s")
                time.sleep(0.2)
            elapsed = time.perf_counter() - started
            rows = db.execute("SELECT status, created_at, updated_at FROM tasks").fetchall()
            e2e = [
                (datetime.fromisoformat(u) - datetime.fromisoformat(c)).total_seconds()
                for _s, c, u in rows
            ]
            statuses: dict[str, int] = {}
            for s, _c, _u in rows:
                statuses[s] = statuses.get(s, 0) + 1
            events = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            db.close()
            # Let the publisher drain, then count what Backbone received.
            deadline = time.monotonic() + 30
            while len(bb.of("agent-runtime.task.completed")) < statuses.get("completed", 0):
                if time.monotonic() > deadline:
                    break
                time.sleep(0.2)
            metrics = urllib.request.urlopen(base + "/metrics", timeout=5).read().decode()
            db_bytes = sum(
                p.stat().st_size for p in (d / "state").iterdir() if p.name.startswith("rt.db")
            )
        finally:
            proc.send_signal(signal.SIGTERM)
            try:
                _out, err = proc.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                proc.kill()
                _out, err = proc.communicate()
        published = bb.of("agent-runtime.task.completed")
        return {
            "tasks": tasks,
            "workers": workers,
            "model_latency_seconds": latency,
            "model_calls": len(llm.requests),
            "statuses": statuses,
            "intake_ms": {
                "p50": round(_pct(intake, 50) * 1000, 1),
                "p95": round(_pct(intake, 95) * 1000, 1),
                "p99": round(_pct(intake, 99) * 1000, 1),
            },
            "submit_rate_per_second": round(tasks / submitted, 1),
            "end_to_end_seconds": {
                "p50": round(_pct(e2e, 50), 2),
                "p95": round(_pct(e2e, 95), 2),
                "max": round(max(e2e), 2),
                "mean": round(statistics.fmean(e2e), 2),
            },
            "throughput_tasks_per_second": round(tasks / elapsed, 2),
            "ideal_tasks_per_second": round(workers / (2 * latency), 2) if latency else None,
            "journal_events": events,
            "published_completions": len({e["subject"]["id"] for e in published}),
            "backbone_rejected": len(bb.rejected),
            "db_bytes_per_task": db_bytes // max(tasks, 1),
            "worker_errors": next(
                (
                    int(float(line.split()[-1]))
                    for line in metrics.splitlines()
                    if line.startswith("crowsnest_runtime_worker_errors_total")
                ),
                None,
            ),
            "clean_shutdown": proc.returncode == 0,
            "stderr_tail": err[-500:] if proc.returncode else "",
        }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tasks", type=int, default=200)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--model-latency", type=float, default=0.2, help="seconds per model call")
    ap.add_argument("--concurrency", type=int, default=16, help="parallel deliveries")
    args = ap.parse_args()
    report = run(args.tasks, args.workers, args.model_latency, args.concurrency)
    print(json.dumps(report, indent=2))
    ok = (
        report["statuses"].get("completed") == args.tasks
        and report["published_completions"] == args.tasks
        and report["backbone_rejected"] == 0
        and report["clean_shutdown"]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    threading.excepthook = lambda a: None  # stub servers' socket noise on shutdown
    sys.exit(main())
