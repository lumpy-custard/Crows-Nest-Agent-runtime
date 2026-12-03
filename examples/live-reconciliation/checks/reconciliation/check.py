"""Reference reconciliation check (ADR-43 protocol v1). Synthetic data only.

An operator-registered deterministic validator for the live reconciliation
task. It knows the business rules; the generic runtime does not. It
independently recomputes the reconciliation from the source CSV files and tests
the agent's result against it:

- totals (invoiced, received, net) equal the recomputed figures;
- internal arithmetic: net = received - invoiced, every row's difference =
  received - invoiced, and the row differences sum to the net difference;
- the discrepancy list has exactly the right invoices (none invented, none
  missing, none listed twice) with the right type and amounts;
- the Markdown report agrees with the summary: every discrepancy appears with
  its type, no invoice id appears that is not in the data, and the totals are
  stated.

Reads the protocol input on stdin and prints one JSON verdict. Parameters:

    invoices / payments: "<shared workspace id>/<file>.csv"
    summary: deliverable name of the summary (default reconciliation_summary)
    report: deliverable name of the Markdown report (optional)
    tolerance: allowed absolute difference in currency units (default 0.005)
"""

from __future__ import annotations

import csv
import json
import re
import sys
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath

TYPES = ("underpaid", "overpaid", "unpaid", "duplicate_payment", "unknown_invoice")
REPORT_WORDS = {
    "underpaid": ("underpaid", "under-paid", "under paid", "short"),
    "overpaid": ("overpaid", "over-paid", "over paid"),
    "unpaid": ("unpaid", "no payment", "not paid"),
    "duplicate_payment": ("duplicate", "paid twice", "double"),
    "unknown_invoice": ("unknown", "no invoice", "orphan", "unmatched"),
}
CENT = Decimal("0.01")


def money(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ValueError(f"{value!r} is not an amount")
    try:
        return Decimal(str(value).replace(",", "").replace("$", "").strip())
    except InvalidOperation:
        raise ValueError(f"{value!r} is not an amount") from None


def shared_file(shared: dict[str, str], ref: str) -> str:
    workspace, _, name = ref.partition("/")
    if workspace not in shared or not name or ".." in PurePosixPath(name).parts:
        raise ValueError(f"parameter {ref!r} does not name a file in a granted workspace")
    return f"{shared[workspace]}/{name}"


def expected_reconciliation(invoices_path: str, payments_path: str):
    invoiced: dict[str, Decimal] = {}
    with open(invoices_path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            invoiced[row["invoice_id"].strip()] = money(row["amount_aud"])
    received: dict[str, Decimal] = {}
    count: dict[str, int] = {}
    with open(payments_path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            inv = row["invoice_id"].strip()
            received[inv] = received.get(inv, Decimal(0)) + money(row["amount_aud"])
            count[inv] = count.get(inv, 0) + 1
    rows = {}
    for inv in sorted(set(invoiced) | set(received)):
        inv_amt = invoiced.get(inv, Decimal(0))
        rec_amt = received.get(inv, Decimal(0))
        diff = (rec_amt - inv_amt).quantize(CENT)
        if inv not in invoiced:
            kind = "unknown_invoice"
        elif inv not in received:
            kind = "unpaid"
        elif count[inv] > 1:
            kind = "duplicate_payment"
        elif diff < 0:
            kind = "underpaid"
        elif diff > 0:
            kind = "overpaid"
        else:
            continue
        rows[inv] = {"type": kind, "invoiced": inv_amt, "received": rec_amt, "difference": diff}
    totals = {
        "total_invoiced": sum(invoiced.values(), Decimal(0)).quantize(CENT),
        "total_received": sum(received.values(), Decimal(0)).quantize(CENT),
    }
    totals["net_difference"] = (totals["total_received"] - totals["total_invoiced"]).quantize(CENT)
    return totals, rows, set(invoiced) | set(received)


def check_summary(summary, totals, expected, tol, findings):
    if not isinstance(summary, dict):
        findings.append("the summary is not an object")
        return
    for key, want in totals.items():
        try:
            got = money(summary.get(key))
        except ValueError:
            findings.append(f"{key} is missing or not a number")
            continue
        if abs(got - want) > tol:
            findings.append(f"{key} is {got}; the source data gives {want}")
    try:
        net = money(summary.get("net_difference"))
        rec, inv = money(summary.get("total_received")), money(summary.get("total_invoiced"))
        if abs((rec - inv) - net) > tol:
            findings.append(
                f"net_difference {net} is not total_received - total_invoiced ({rec - inv})"
            )
    except ValueError:
        pass
    rows = summary.get("discrepancies")
    if not isinstance(rows, list):
        findings.append("discrepancies is missing or not a list")
        return
    seen: dict[str, dict] = {}
    row_sum = Decimal(0)
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get("invoice_id"), str):
            findings.append(f"discrepancy #{i + 1} has no invoice_id")
            continue
        inv = row["invoice_id"].strip()
        if inv in seen:
            findings.append(f"{inv} is listed more than once")
            continue
        seen[inv] = row
        try:
            r_inv, r_rec, r_diff = (
                money(row.get(k)) for k in ("invoiced_amount", "received_amount", "difference")
            )
        except ValueError as exc:
            findings.append(f"{inv}: {exc}")
            continue
        row_sum += r_diff
        if abs((r_rec - r_inv) - r_diff) > tol:
            findings.append(
                f"{inv}: difference {r_diff} is not received - invoiced ({r_rec - r_inv})"
            )
        want = expected.get(inv)
        if want is None:
            continue
        if row.get("type") != want["type"]:
            findings.append(f"{inv} is classified {row.get('type')!r}; it is {want['type']}")
        for key, label in (
            ("invoiced", "invoiced_amount"),
            ("received", "received_amount"),
            ("difference", "difference"),
        ):
            got = money(row.get(label))
            if abs(got - want[key]) > tol:
                findings.append(f"{inv}: {label} is {got}; the source data gives {want[key]}")
    invented = sorted(set(seen) - set(expected))
    if invented:
        findings.append(f"discrepancies not supported by the data: {', '.join(invented)}")
    missing = sorted(set(expected) - set(seen))
    if missing:
        findings.append(f"discrepancies missing from the summary: {', '.join(missing)}")
    try:
        net = money(summary.get("net_difference"))
        if abs(row_sum - net) > tol:
            findings.append(
                f"discrepancy differences sum to {row_sum}, but net_difference is {net}"
            )
    except ValueError:
        pass


def amount_forms(value: Decimal) -> tuple[str, ...]:
    plain = f"{abs(value):.2f}"
    return (plain, f"{abs(value):,.2f}")


def check_report(text: str, totals, expected, known_ids, findings):
    lines = text.lower().splitlines()
    for inv, want in sorted(expected.items()):
        hits = [ln for ln in lines if inv.lower() in ln]
        if not hits:
            findings.append(f"the report does not mention {inv}")
            continue
        words = REPORT_WORDS[want["type"]]
        if not any(w in ln for ln in hits for w in words):
            findings.append(f"the report does not describe {inv} as {want['type']}")
    mentioned = set(re.findall(r"\b[A-Z]{2,5}-\d{3,}\b", text))
    invented = sorted(m for m in mentioned if m.startswith("INV-") and m not in known_ids)
    if invented:
        findings.append(f"the report names invoices not in the data: {', '.join(invented)}")
    for key, value in totals.items():
        if not any(form in text for form in amount_forms(value)):
            findings.append(f"the report does not state {key} ({value})")


def main() -> int:
    request = json.load(sys.stdin)
    params = request.get("params", {})
    shared = request.get("shared", {})
    deliverables = request.get("deliverables", {})
    findings: list[str] = []
    try:
        tol = money(params.get("tolerance", "0.005"))
        totals, expected, known = expected_reconciliation(
            shared_file(shared, params.get("invoices", "")),
            shared_file(shared, params.get("payments", "")),
        )
    except (OSError, KeyError, ValueError) as exc:
        # A misconfigured check cannot judge: exit non-zero so the runtime fails closed.
        print(f"cannot load source data: {exc}", file=sys.stderr)
        return 2
    summary_entry = deliverables.get(params.get("summary", "reconciliation_summary"))
    if summary_entry is None:
        findings.append("the summary deliverable is missing")
    else:
        check_summary(summary_entry.get("value"), totals, expected, tol, findings)
    report_name = params.get("report")
    if report_name:
        entry = deliverables.get(report_name)
        if not entry or "file" not in entry:
            findings.append(f"the report deliverable {report_name!r} is not a file")
        else:
            with open(entry["file"], encoding="utf-8") as fh:
                check_report(fh.read(), totals, expected, known, findings)
    print(json.dumps({"passed": not findings, "findings": findings}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
