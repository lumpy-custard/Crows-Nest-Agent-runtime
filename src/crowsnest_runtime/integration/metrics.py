"""Operational metrics in the Prometheus text format (Phase 6, ADR-42).

Gauges come from the durable store (so every process reports the same truth);
counters and durations for attempts run by this process are kept in memory.
Metric labels never carry task content, identities or secrets: only states,
outcomes and reasons, all bounded sets.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from typing import Any

PREFIX = "crowsnest_runtime"
# Upper bounds (seconds) for the attempt duration histogram.
BUCKETS = (1, 5, 15, 60, 300, 900, 3600)


class ProcessMetrics:
    """Counters for attempts run in this process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.started = time.monotonic()
        self.attempts: dict[tuple[str, str], int] = defaultdict(int)
        self.buckets: dict[float, int] = defaultdict(int)
        self.duration_sum = 0.0
        self.duration_count = 0
        self.model_tokens = 0
        self.tool_calls = 0
        self.errors = 0

    def record_attempt(self, record: Any, seconds: float) -> None:
        result = getattr(record, "result", None)
        status = record.status.value
        reason = record.status_reason or ""
        if result is not None and result.failure_report is not None:
            reason = result.failure_report.reason
        with self._lock:
            self.attempts[(status, _bounded(reason))] += 1
            self.duration_sum += seconds
            self.duration_count += 1
            for b in BUCKETS:
                if seconds <= b:
                    self.buckets[b] += 1
            if result is not None:
                self.model_tokens += result.resource_usage.model_tokens
                self.tool_calls += result.resource_usage.tool_calls

    def record_error(self) -> None:
        with self._lock:
            self.errors += 1


def _bounded(reason: str) -> str:
    # Reasons are runtime-defined identifiers; anything else is folded together.
    return reason if reason.replace("_", "").isalnum() and len(reason) <= 40 else "other"


def _line(name: str, value: float, labels: dict[str, str] | None = None) -> str:
    if labels:
        inner = ",".join(f'{k}="{_escape(v)}"' for k, v in sorted(labels.items()))
        return f"{PREFIX}_{name}{{{inner}}} {value:g}"
    return f"{PREFIX}_{name} {value:g}"


def _escape(v: str) -> str:
    return v.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


EXECUTION_STATES = ("ready", "unavailable", "mismatch", "unchecked")
BACKBONE_STATES = ("connected", "rejected", "unreachable", "misconfigured", "unchecked")


def render(
    stats: dict[str, Any],
    process: ProcessMetrics | None = None,
    execution: Any = None,
    deferred: int | None = None,
    backbone: Any = None,
) -> str:
    out: list[str] = []

    def gauge(name: str, help_text: str, rows: list[tuple[dict[str, str] | None, float]]):
        out.append(f"# HELP {PREFIX}_{name} {help_text}")
        out.append(f"# TYPE {PREFIX}_{name} gauge")
        out.extend(_line(name, v, labels) for labels, v in rows)

    gauge(
        "tasks",
        "Tasks by state.",
        [({"status": s}, n) for s, n in sorted(stats["tasks"].items())],
    )
    gauge(
        "oldest_queued_seconds",
        "Age of the oldest queued task.",
        [(None, stats["oldest_queued_seconds"])],
    )
    gauge(
        "expired_leases", "Running tasks whose lease has lapsed.", [(None, stats["expired_leases"])]
    )
    gauge(
        "awaiting_approval",
        "Calls waiting for a person's approval.",
        [(None, stats["awaiting_approval"])],
    )
    gauge(
        "awaiting_input",
        "Questions waiting for a person's answer.",
        [(None, stats["awaiting_input"])],
    )
    gauge(
        "uncertain_actions",
        "Actions with an unknown outcome awaiting resolution.",
        [(None, stats["uncertain_actions"])],
    )
    gauge("journal_events", "Events in the durable journal.", [(None, stats["events"])])
    if stats["publish_lag"] is not None:
        gauge(
            "publish_lag_events",
            "Journal events not yet considered for Backbone.",
            [(None, stats["publish_lag"])],
        )
    gauge(
        "publish_failures",
        "Events Backbone refused permanently.",
        [(None, stats["publish_failures"])],
    )
    gauge(
        "deliveries",
        "Backbone deliveries received, by outcome.",
        [({"outcome": o}, n) for o, n in sorted(stats["deliveries"].items())],
    )
    if execution is not None:
        # ADR-48: one series per state, 1 for the current one (a bounded set).
        gauge(
            "execution_state",
            "Worker daemon state: ready, unavailable, mismatch or unchecked.",
            [({"state": st}, 1 if execution.state == st else 0) for st in EXECUTION_STATES],
        )
    if backbone is not None:
        # ADR-49: the Backbone connectivity check, one series per state.
        gauge(
            "backbone_connectivity_state",
            "Backbone boundary: connected, rejected, unreachable, misconfigured or unchecked.",
            [({"state": st}, 1 if backbone.state == st else 0) for st in BACKBONE_STATES],
        )
    if deferred is not None:
        out.append(
            f"# HELP {PREFIX}_attempts_deferred_total Attempts deferred because execution "
            "was unavailable."
        )
        out.append(f"# TYPE {PREFIX}_attempts_deferred_total counter")
        out.append(_line("attempts_deferred_total", deferred))
    if process is not None:
        with process._lock:
            out.append(f"# HELP {PREFIX}_attempts_total Attempts finished by this process.")
            out.append(f"# TYPE {PREFIX}_attempts_total counter")
            for (status, reason), n in sorted(process.attempts.items()):
                out.append(_line("attempts_total", n, {"status": status, "reason": reason}))
            out.append(f"# HELP {PREFIX}_attempt_seconds Attempt wall-clock duration.")
            out.append(f"# TYPE {PREFIX}_attempt_seconds histogram")
            for b in BUCKETS:
                out.append(_line("attempt_seconds_bucket", process.buckets[b], {"le": f"{b:g}"}))
            out.append(_line("attempt_seconds_bucket", process.duration_count, {"le": "+Inf"}))
            out.append(_line("attempt_seconds_sum", round(process.duration_sum, 3)))
            out.append(_line("attempt_seconds_count", process.duration_count))
            for name, value, text in (
                (
                    "model_tokens_total",
                    process.model_tokens,
                    "Model tokens used by finished attempts.",
                ),
                ("tool_calls_total", process.tool_calls, "Tool calls made by finished attempts."),
                ("worker_errors_total", process.errors, "Unexpected worker or publisher errors."),
            ):
                out.append(f"# HELP {PREFIX}_{name} {text}")
                out.append(f"# TYPE {PREFIX}_{name} counter")
                out.append(_line(name, value))
            out.append(f"# TYPE {PREFIX}_uptime_seconds gauge")
            out.append(_line("uptime_seconds", round(time.monotonic() - process.started, 1)))
    return "\n".join(out) + "\n"
