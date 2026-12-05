# ADR-44: Operator-bounded check parameters and field-bound report validation

**Date:** 2026-12-04

**Status:** Proposed; Phase 4.2. Remediates the Phase 4.1 acceptance findings P4.1-01 and P4.1-02 (work packages VAL-11 to VAL-14). Amends ADR-43; does not reopen it. Extended by ADR-45 (mandatory validation coverage).

## Context
The Phase 4.1 acceptance run found two financial integrity defects:
- **P4.1-01 (High).** The reference reconciliation check accepted a Markdown report that reversed the sign of the net difference (+$282.75 surplus instead of −$282.75 shortfall). The structured result was correct; the human-readable report was not, yet the task completed with `validation.passed`. The check searched for the *absolute* value of each total *anywhere* in the document, so it bound no figure to its field and ignored signs.
- **P4.1-02 (High, policy enforcement).** A task passed `tolerance: "1000000"` to the check, and an arithmetically inconsistent result passed. ADR-43 let a task supply any parameters to a check. A director (or an agent acting through one) could therefore weaken the validation standard the operator imposed. This is a governance weakness, not a model competency issue.

Domain rules must stay out of the core (ADR-19, ADR-43).

## Decision
**1. The operator bounds check parameters (VAL-12, VAL-13).** Each registered check declares the parameters it accepts in `runtime.yaml` (`checks[].params`). The runtime enforces them when the task is admitted, before any work is done.
- A rule has a `type` (`string`, `decimal`, `integer` or `boolean`). It can also set:
  - `required`;
  - `default` (used when the task omits the parameter);
  - `fixed` (the operator's value: the task may omit or repeat it, never change it);
  - `enum`;
  - `pattern` (matched in full) and `max_length` for strings;
  - inclusive `minimum` / `maximum` for numbers.
- Decimals are parsed exactly (no binary floating point), must be finite, and reach the check as canonical strings.
- **Closed by default.** A parameter the operator did not declare is refused. A check that declares no parameters accepts none.
- **Tighten, never loosen.** Bounds let a task choose a stricter value inside the operator's range, never one outside it. The operator decides which direction is stricter for each parameter.
- The operator's own `default`, `fixed` and `enum` values must satisfy the operator's own rules, or the configuration does not load.
- Checks that policy requires but the task does not name run with the operator's defaults and fixed values.
- A violation rejects the task with `invalid_check_params`, naming every problem. A required parameter that is missing is refused the same way, instead of failing validation after the work is done.

| Parameter | Authority |
|---|---|
| Accepted parameters, their bounds and fixed values | Operator (`checks[].params`) |
| Mandatory checks | Operator (risk classes, agent rules) |
| Check version and digest | Operator |
| Task-specific input selection | Director, within the operator's rules |
| A tolerance or similar bound | May be tightened within the operator's range, never loosened |
| Verdict | The check, run by the runtime |

**2. The reference check compares exact cents and refuses unknown parameters (VAL-13).** The reconciliation check has no tolerance. Every amount is quantised to cents (half-up) and compared exactly, so binary rounding in the agent's code (17273.350000000002) is accepted but a one-cent difference is not. As defence in depth, the check refuses to judge if it receives a parameter it does not know. Validation then fails closed (`validation_unavailable`), even if an operator rule were to let one through.

**3. Report figures are bound to their fields and signed (VAL-11).** The reference check now reads the report figure by figure:
- **Totals.** Each total must be stated after its label (`Total invoiced`, `Total received`, `Net difference`, and close variants), in prose, as a label-first table row, as a totals column, or as a `Total` row of the discrepancy table. **Every** statement is checked, not just one.
- **Discrepancy tables.** Amounts are read by column header (invoiced, received, difference) and must equal *that invoice's* figure for *that field*.
- **Prose about an invoice.** Every amount on the line must be one of its figures or a total. An explicitly signed amount must match a signed figure.
- **Signs.** `-282.75`, `−282.75`, `-$282.75`, `$-282.75` and `(282.75)` are negative. `+282.75` is positive. An unsigned amount is negative only with a shortfall word (shortfall, deficit, short, underpayment, owing), and is otherwise positive. A sign that contradicts a shortfall/surplus word next to it is a finding, and so is an invoice described as a surplus when its difference is negative (or the reverse).
- Amounts have exactly two decimals; invoice numbers, counts, dates and percentages are not amounts.

**4. Regression tests (VAL-14).** `tests/test_validation_integrity.py` reproduces both acceptance defects, on the independent acceptance fixture and on the shipped data, through the check and end to end through the runtime. It also covers the parameter mechanism and its configuration.

## Consequences
- **Configuration.** Every registered check that takes task parameters must declare them under `checks[].params`. Checks were introduced in the unreleased 0.8.0, so no released configuration is affected. The shipped example declares `invoices`, `payments`, `summary` and `report`, and no tolerance.
- **Acceptance harnesses.** A probe that passes an undeclared parameter, such as the Phase 4.1 tolerance probe, is now rejected before it runs (`invalid_check_params`), not at validation (`validation_failed` / `validation_unavailable`). The harness must accept that reason as a rejection.
- **Reports are held to the data.** A report that states a total without its label, or with an unsigned amount for a negative figure, now fails validation and gets a correction cycle. Task instructions should ask for signed amounts.
- **Remaining risk.** Free-form prose can still state a figure the check cannot bind to a field. The lasting fix is not to have a model transcribe verified figures at all: render amounts, tables and classifications deterministically from the canonical result, and let the agent write only commentary (ART-01, future; aligned with the Crows Nest Artifact Engine).
- **Out of scope.** The reviewer protocol and competency work (REV-01 to REV-03) is assessed separately unless it turns up a runtime defect.
