"""Reference reconciliation check (ADR-43 protocol v1). Synthetic data only.

An operator-registered deterministic validator for the live reconciliation
task. It knows the business rules; the generic runtime does not. It
independently recomputes the reconciliation from the source CSV files and tests
the agent's result against it. Every amount is compared in exact cents: there
is no tolerance, and no parameter can loosen a comparison (ADR-44).

- totals (invoiced, received, net) equal the recomputed figures;
- internal arithmetic: net = received - invoiced, every row's difference =
  received - invoiced, and the row differences sum to the net difference;
- the discrepancy list has exactly the right invoices (none invented, none
  missing, none listed twice) with the right type and amounts;
- the Markdown report agrees with the source data, figure by figure:
  - every discrepancy appears with its type, and no invoice id appears that is
    not in the data;
  - each total is stated, and every statement of it is bound to its label and
    carries the right sign ("-282.75", "(282.75)" and "282.75 shortfall" are
    negative; "+282.75" and "282.75 surplus" are positive; a bare amount is
    positive);
  - amounts in a discrepancy table are read by column header and must equal
    that invoice's invoiced, received or (signed) difference figure; amounts
    on a prose line about an invoice must be one of its figures or a total,
    and a sign or shortfall/surplus word must agree with its difference.

Reads the protocol input on stdin and prints one JSON verdict. Parameters:

    invoices / payments: "<shared workspace id>/<file>.csv", declared by the operator
                         as authoritative inputs: the check reads the runtime's
                         snapshot (``inputs``), taken before the agent ran and
                         verified by hash, never the live workspace (ADR-46)
    summary: deliverable name of the summary (required)
    report: deliverable name of the Markdown report (required, unless scope is
            summary_only)
    scope: "full" (default) or "summary_only". Reduced coverage is never the
           result of an omission: it must be asked for, and operators fix it
           in a separately registered, separately authorised check (ADR-45).

Any other parameter (for example a tolerance), or a missing required one, means
the check was configured for a different contract: it refuses to judge, so
validation fails closed.

Defence in depth (ADR-45): the check reads only the runtime's evidence copies,
verifies each against the SHA-256 the runtime recorded, and confirms that a
structured summary's value is that file's content. Its verdict lists what it
examined ("checked"): the deliverables and the input snapshots, with their
hashes, so the runtime can confirm the coverage and the input evidence.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import sys
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

TYPES = ("underpaid", "overpaid", "unpaid", "duplicate_payment", "unknown_invoice")
REPORT_WORDS = {
    "underpaid": ("underpaid", "under-paid", "under paid", "short"),
    "overpaid": ("overpaid", "over-paid", "over paid"),
    "unpaid": ("unpaid", "no payment", "not paid"),
    "duplicate_payment": ("duplicate", "paid twice", "double"),
    "unknown_invoice": ("unknown", "no invoice", "orphan", "unmatched"),
}
CENT = Decimal("0.01")
PARAMS = frozenset({"invoices", "payments", "summary", "report", "scope"})
SCOPES = ("full", "summary_only")


class CannotJudge(Exception):
    """The input is not what this check is for: no verdict (exit 2, fail closed)."""


def evidence_bytes(name: str, entry: dict) -> bytes:
    """The runtime's evidence copy, verified against the hash the runtime recorded."""
    path, want = entry.get("file"), entry.get("sha256")
    if not isinstance(path, str) or not path.startswith("/") or not isinstance(want, str):
        raise CannotJudge(f"deliverable {name!r} has no evidence file and hash")
    with open(path, "rb") as fh:
        data = fh.read()
    if hashlib.sha256(data).hexdigest() != want:
        raise CannotJudge(f"deliverable {name!r} does not match its recorded hash")
    return data


def money(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ValueError(f"{value!r} is not an amount")
    try:
        return Decimal(str(value).replace(",", "").replace("$", "").strip())
    except InvalidOperation:
        raise ValueError(f"{value!r} is not an amount") from None


def cents(value: object) -> Decimal:
    """An amount as exact cents. JSON floats such as 17273.350000000002 (binary
    rounding in the agent's code) become 17273.35; nothing wider is forgiven."""
    return money(value).quantize(CENT, rounding=ROUND_HALF_UP)


def input_file(inputs: dict, name: str) -> str:
    """The snapshot of an authoritative input (ADR-46), verified against its hash.

    Never the live shared workspace: the agent could have changed that.
    """
    entry = inputs.get(name)
    if not isinstance(entry, dict):
        raise CannotJudge(f"input {name!r} was not captured by the runtime")
    path, want = entry.get("file"), entry.get("sha256")
    if not isinstance(path, str) or not path.startswith("/") or not isinstance(want, str):
        raise CannotJudge(f"input {name!r} has no snapshot file and hash")
    with open(path, "rb") as fh:
        if hashlib.sha256(fh.read()).hexdigest() != want:
            raise CannotJudge(f"input {name!r} does not match its recorded hash")
    return path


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


def check_summary(summary, totals, expected, findings):
    if not isinstance(summary, dict):
        findings.append("the summary is not an object")
        return
    for key, want in totals.items():
        try:
            got = cents(summary.get(key))
        except ValueError:
            findings.append(f"{key} is missing or not a number")
            continue
        if got != want:
            findings.append(f"{key} is {got}; the source data gives {want}")
    try:
        net = cents(summary.get("net_difference"))
        rec, inv = cents(summary.get("total_received")), cents(summary.get("total_invoiced"))
        if rec - inv != net:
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
                cents(row.get(k)) for k in ("invoiced_amount", "received_amount", "difference")
            )
        except ValueError as exc:
            findings.append(f"{inv}: {exc}")
            continue
        row_sum += r_diff
        if r_rec - r_inv != r_diff:
            findings.append(
                f"{inv}: difference {r_diff} is not received - invoiced ({r_rec - r_inv})"
            )
        want = expected.get(inv)
        if want is None:
            continue
        if row.get("type") != want["type"]:
            findings.append(f"{inv} is classified {row.get('type')!r}; it is {want['type']}")
        for key, label, got in (
            ("invoiced", "invoiced_amount", r_inv),
            ("received", "received_amount", r_rec),
            ("difference", "difference", r_diff),
        ):
            if got != want[key]:
                findings.append(f"{inv}: {label} is {got}; the source data gives {want[key]}")
    invented = sorted(set(seen) - set(expected))
    if invented:
        findings.append(f"discrepancies not supported by the data: {', '.join(invented)}")
    missing = sorted(set(expected) - set(seen))
    if missing:
        findings.append(f"discrepancies missing from the summary: {', '.join(missing)}")
    try:
        net = cents(summary.get("net_difference"))
        if row_sum != net:
            findings.append(
                f"discrepancy differences sum to {row_sum}, but net_difference is {net}"
            )
    except ValueError:
        pass


# --- report: every figure bound to its field, with its sign -----------------------

INVOICE_ID = re.compile(r"\b[A-Z]{2,5}-\d{3,}\b")
# An amount has exactly two decimals, so invoice numbers and counts are not amounts.
# Negative: "-1.00", "−1.00" (minus sign), "–1.00" (en dash), "-$1.00",
# "$-1.00", "(1.00)". Positive: "+1.00" or a bare amount. Percentages are not amounts.
AMOUNT = re.compile(
    r"(?<![\w.$])(?P<open>\(\s*)?(?P<sign>[-+−–])?(?:A?\$|AUD ?)?"
    r"(?P<sign2>[-+−–])?(?P<num>\d{1,3}(?:,\d{3})+|\d+)\.(?P<dec>\d{2})(?!\d|\.\d|\s*%)"
    r"(?P<close>\s*\))?"
)
# Direction words. Classification words (underpaid, overpaid) are left out: they
# name a type, and the type is checked on its own.
NEGATIVE_WORDS = re.compile(r"\b(shortfall|deficit|short|underpayment|owing)\b")
POSITIVE_WORDS = re.compile(r"\b(surplus|excess|overpayment|in credit)\b")
TOTAL_LABELS = {
    "total_invoiced": r"total\s+invoiced|invoiced\s+total|total\s+(?:invoices?|billed)\b",
    "total_received": r"total\s+received|received\s+total|total\s+(?:payments?|paid)\b",
    "net_difference": r"net\s+(?:difference|variance|position|balance)|overall\s+difference",
}
TOTAL_LABEL = re.compile("|".join(f"(?P<{k}>{v})" for k, v in TOTAL_LABELS.items()))
COLUMN_FIELDS = (
    # Column header -> discrepancy field. Order matters: "invoice id" is not "invoiced".
    ("id", re.compile(r"^(invoice|invoice\s*(id|no\.?|number|#)|id)$")),
    ("difference", re.compile(r"diff|variance|net|shortfall|over\s*/\s*under")),
    ("invoiced", re.compile(r"invoiced|invoice\s+(amount|total|value)|billed")),
    ("received", re.compile(r"received|paid|payments?")),
)
TOTAL_FOR_COLUMN = {
    "invoiced": "total_invoiced",
    "received": "total_received",
    "difference": "net_difference",
}


class Amount:
    def __init__(self, m: re.Match) -> None:
        self.text = m.group(0).strip()
        self.magnitude = Decimal(m.group("num").replace(",", "") + "." + m.group("dec"))
        sign = m.group("sign") or m.group("sign2")
        if m.group("open") and m.group("close"):
            self.explicit = -1
        elif sign in ("-", "−", "–"):
            self.explicit = -1
        elif sign == "+":
            self.explicit = 1
        else:
            self.explicit = 0

    def signed(self, context: str) -> tuple[Decimal | None, str | None]:
        """The value, signed by its own sign or else by a shortfall/surplus word in
        ``context``. Returns (None, reason) when the sign and the words disagree."""
        neg = bool(NEGATIVE_WORDS.search(context))
        pos = bool(POSITIVE_WORDS.search(context))
        if self.explicit and self.magnitude:
            if (self.explicit < 0 and pos and not neg) or (self.explicit > 0 and neg and not pos):
                word = "surplus" if self.explicit < 0 else "shortfall"
                return None, f"{self.text} is signed one way but described as a {word}"
            return self.magnitude * self.explicit, None
        if neg and not pos:
            return -self.magnitude, None
        return self.magnitude, None


def amounts(text: str) -> list[Amount]:
    return [Amount(m) for m in AMOUNT.finditer(text)]


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _column_field(header: str) -> str | None:
    h = re.sub(r"[*_`]", "", header).strip().lower()
    if TOTAL_LABEL.search(h):
        return None
    for name, pattern in COLUMN_FIELDS:
        if pattern.search(h):
            return name
    return None


def _total_label(text: str) -> str | None:
    m = TOTAL_LABEL.search(text.lower())
    return m.lastgroup if m else None


class ReportCheck:
    def __init__(self, totals, expected, findings) -> None:
        self.totals = totals
        self.expected = expected
        self.findings = findings
        self.stated: set[str] = set()

    # One statement of a total: compare its signed value exactly.
    def total(self, key: str, amount: Amount, context: str) -> None:
        self.stated.add(key)
        value, problem = amount.signed(context.lower())
        want = self.totals[key]
        if problem:
            self.findings.append(f"the report's {key}: {problem}; the source data gives {want}")
        elif value != want:
            self.findings.append(
                f"the report states {key} as {amount.text} ({value}); the source data gives {want}"
            )

    def row_field(self, inv: str, field: str, amount: Amount, context: str) -> None:
        want = self.expected[inv][field]
        value, problem = amount.signed(context.lower())
        if problem:
            self.findings.append(f"the report's {inv} {field}: {problem}; it is {want}")
        elif value != want:
            self.findings.append(
                f"the report states the {field} of {inv} as {amount.text} ({value}); "
                f"the source data gives {want}"
            )

    def direction(self, inv: str, text: str) -> None:
        diff = self.expected[inv]["difference"]
        low = text.lower()
        if diff < 0 and POSITIVE_WORDS.search(low) and not NEGATIVE_WORDS.search(low):
            self.findings.append(
                f"the report describes {inv} as a surplus; its difference is {diff}"
            )
        if diff > 0 and NEGATIVE_WORDS.search(low) and not POSITIVE_WORDS.search(low):
            self.findings.append(
                f"the report describes {inv} as a shortfall; its difference is {diff}"
            )

    def table(self, rows: list[list[str]]) -> None:
        header, body = rows[0], rows[1:]
        if body and all(re.fullmatch(r":?-{2,}:?", c.replace(" ", "")) for c in body[0] if c):
            body = body[1:]
        columns = [_column_field(h) for h in header]
        header_totals = [_total_label(h) for h in header]
        for cells in body:
            line = " | ".join(cells)
            ids = [i for i in INVOICE_ID.findall(line) if i in self.expected]
            if len(ids) == 1:
                inv = ids[0]
                self.direction(inv, line)
                for field, cell in zip(columns, cells, strict=False):
                    if field in ("invoiced", "received", "difference"):
                        for a in amounts(cell)[:1]:
                            self.row_field(inv, field, a, cell)
                continue
            if ids:
                continue
            label = _total_label(cells[0]) if cells else None
            if label:  # | Net difference | -282.75 | shortfall |
                rest = " | ".join(cells[1:])
                for a in amounts(rest)[:1]:
                    self.total(label, a, rest)
                continue
            if cells and re.match(r"^\W*total\b", cells[0].lower()):  # | Total | ... |
                for field, cell in zip(columns, cells, strict=False):
                    key = TOTAL_FOR_COLUMN.get(field or "")
                    if key:
                        for a in amounts(cell)[:1]:
                            self.total(key, a, cell)
                continue
            for key, cell in zip(header_totals, cells, strict=False):  # totals as columns
                if key:
                    for a in amounts(cell)[:1]:
                        self.total(key, a, cell)

    def prose(self, line: str) -> None:
        # Totals: the first amount after each label, up to the next label.
        labels = list(TOTAL_LABEL.finditer(line.lower()))
        for n, m in enumerate(labels):
            end = labels[n + 1].start() if n + 1 < len(labels) else len(line)
            segment = line[m.end() : end]
            for a in amounts(segment)[:1]:
                self.total(m.lastgroup, a, segment)
        # Invoices: every amount on the line is one of their figures or a total.
        ids = sorted({i for i in INVOICE_ID.findall(line) if i in self.expected})
        if not ids or labels:
            return
        if len(ids) == 1:
            self.direction(ids[0], line)
        magnitudes = {abs(v) for v in self.totals.values()}
        signed = set(self.totals.values())
        for inv in ids:
            figures = [self.expected[inv][k] for k in ("invoiced", "received", "difference")]
            magnitudes |= {abs(v) for v in figures}
            signed |= set(figures)
        for a in amounts(line):
            if a.magnitude not in magnitudes:
                self.findings.append(
                    f"the report gives {a.text} for {', '.join(ids)}; "
                    "it is not one of its figures in the source data"
                )
            elif a.explicit and a.magnitude and a.magnitude * a.explicit not in signed:
                self.findings.append(
                    f"the report gives {a.text} for {', '.join(ids)}; the sign is wrong"
                )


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
    mentioned = set(INVOICE_ID.findall(text))
    invented = sorted(m for m in mentioned if m.startswith("INV-") and m not in known_ids)
    if invented:
        findings.append(f"the report names invoices not in the data: {', '.join(invented)}")

    rc = ReportCheck(totals, expected, findings)
    table: list[list[str]] = []
    for raw in [*text.splitlines(), ""]:
        if raw.strip().startswith("|"):
            table.append(_cells(raw))
            continue
        if table:
            rc.table(table)
            table = []
        rc.prose(raw)
    for key, value in totals.items():
        if key not in rc.stated:
            findings.append(f"the report does not state {key} ({value}) with its label")


def main() -> int:
    try:
        return judge(json.load(sys.stdin))
    except CannotJudge as exc:
        # A misconfigured check cannot judge: exit non-zero so the runtime fails closed.
        print(str(exc), file=sys.stderr)
        return 2


def judge(request: dict) -> int:
    params = request.get("params", {})
    deliverables = request.get("deliverables", {})
    findings: list[str] = []
    checked: list[dict] = []
    unknown = sorted(set(params) - PARAMS)
    if unknown:
        # Configured for a different contract (or an attempt to loosen it): no verdict.
        raise CannotJudge(f"unknown parameter(s) {unknown}; amounts are compared in exact cents")
    scope = params.get("scope", "full")
    if scope not in SCOPES:
        raise CannotJudge(f"scope must be one of {SCOPES}")
    summary_name, report_name = params.get("summary"), params.get("report")
    if not isinstance(summary_name, str) or not summary_name:
        raise CannotJudge("the summary parameter is required")
    if scope == "full" and (not isinstance(report_name, str) or not report_name):
        raise CannotJudge("the report parameter is required unless scope is summary_only")
    if scope == "summary_only" and report_name is not None:
        raise CannotJudge("a summary_only check takes no report parameter")
    inputs = request.get("inputs", {})
    try:
        totals, expected, known = expected_reconciliation(
            input_file(inputs, "invoices"), input_file(inputs, "payments")
        )
    except (OSError, KeyError, ValueError) as exc:
        raise CannotJudge(f"cannot load source data: {exc}") from None
    # Bind the verdict to the input evidence it was reached on (ADR-46).
    checked.extend({"input": n, "sha256": inputs[n]["sha256"]} for n in ("invoices", "payments"))

    entry = deliverables.get(summary_name)
    if entry is None:
        findings.append(f"the summary deliverable {summary_name!r} is missing")
    elif entry.get("kind") != "structured":
        # Never a pass; still recomputed, so the agent learns everything that is wrong.
        findings.append(f"the summary {summary_name!r} is not a verified structured file")
        check_summary(entry.get("value"), totals, expected, findings)
    else:
        try:
            content = json.loads(evidence_bytes(summary_name, entry))
        except ValueError:
            raise CannotJudge(f"the summary {summary_name!r} evidence is not JSON") from None
        if content != entry.get("value"):
            raise CannotJudge(f"the summary {summary_name!r} value is not its file's content")
        check_summary(content, totals, expected, findings)
        checked.append({"deliverable": summary_name, "sha256": entry["sha256"]})

    if scope == "full":
        entry = deliverables.get(report_name)
        if not entry or entry.get("kind") != "artifact" or "file" not in entry:
            findings.append(f"the report deliverable {report_name!r} is not a file")
        else:
            try:
                text = evidence_bytes(report_name, entry).decode("utf-8")
            except UnicodeDecodeError:
                raise CannotJudge(f"the report {report_name!r} is not UTF-8") from None
            check_report(text, totals, expected, known, findings)
            checked.append({"deliverable": report_name, "sha256": entry["sha256"]})
    print(json.dumps({"passed": not findings, "findings": findings, "checked": checked}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
