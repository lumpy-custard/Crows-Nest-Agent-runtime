"""Live acceptance: a real LLM completes a synthetic reconciliation autonomously.

Opt-in only: set CROWSNEST_LIVE_LLM=1 (needs a reachable OpenAI-compatible
endpoint and the worker image). Override the endpoint with
CROWSNEST_LLM_BASE_URL. Nothing about the model's decisions is scripted. The
runtime itself verifies the result (files read by the runtime, the registered
reference check, an independent reviewer); the figures are also checked here
against values computed independently.
"""

from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from crowsnest_runtime.cli import main

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "live-reconciliation"
IMAGE = "crowsnest-runtime-worker:latest"


def _ready() -> bool:
    if os.environ.get("CROWSNEST_LIVE_LLM") != "1" or not shutil.which("docker"):
        return False
    return (
        subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode == 0
    )


pytestmark = pytest.mark.skipif(
    not _ready(), reason="set CROWSNEST_LIVE_LLM=1 with a reachable model endpoint and worker image"
)

CENT = Decimal("0.01")


def expected_reconciliation(data: Path) -> dict:
    """Independent reference calculation."""
    invoiced = {}
    with (data / "invoices.csv").open() as fh:
        for row in csv.DictReader(fh):
            invoiced[row["invoice_id"]] = Decimal(row["amount_aud"])
    received: dict[str, list[Decimal]] = defaultdict(list)
    with (data / "payments.csv").open() as fh:
        for row in csv.DictReader(fh):
            received[row["invoice_id"]].append(Decimal(row["amount_aud"]))
    diffs = {}
    for inv in sorted(set(invoiced) | set(received)):
        got = sum(received.get(inv, []), Decimal(0))
        diff = got - invoiced.get(inv, Decimal(0))
        if diff != 0 or len(received.get(inv, [])) > 1:
            diffs[inv] = diff
    total_inv = sum(invoiced.values(), Decimal(0))
    total_rec = sum((sum(v, Decimal(0)) for v in received.values()), Decimal(0))
    return {
        "total_invoiced": total_inv,
        "total_received": total_rec,
        "net_difference": total_rec - total_inv,
        "differences": diffs,
    }


def money(value) -> Decimal:
    return Decimal(str(value).replace(",", "").replace("$", "").strip()).quantize(CENT)


def _evaluate_and_sign_off(project: Path, agent: str) -> None:
    """The governed path to activation (ADR-40): evaluate live, then sign off.

    The evaluation is real (the live model against the shipped suite, including a
    full reconciliation of a variant dataset in a real worker, checked by the
    reference check). The sign-off stands in for the operator running this opt-in
    acceptance test.
    """
    report = project / "evals" / f"{agent}-v1.json"
    code = main(
        [
            "definitions",
            "evaluate",
            agent,
            "1",
            "--suite",
            str(EXAMPLE / "evals" / f"{agent}.yaml"),
            "--out",
            str(report),
            "-c",
            str(project / "runtime.yaml"),
        ]
    )
    evidence = ROOT / "var" / "live" / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    shutil.copy(report, evidence)
    assert code == 0, f"evaluation failed; see {evidence / report.name}"
    with (project / "agents" / f"{agent}.yaml").open("a") as fh:
        fh.write(
            "activation: {approved_by: live-test-operator, approved_at: 2026-12-03T00:00:00Z, "
            f"evaluation_report: {report}, note: opt-in live acceptance}}\n"
        )


@pytest.fixture
def project(tmp_path):
    cfg = yaml.safe_load((EXAMPLE / "runtime.yaml").read_text())
    cfg["execution"]["workspace_root"] = str(tmp_path / "workspaces")
    cfg["results_dir"] = str(tmp_path / "results")
    if os.environ.get("CROWSNEST_LLM_BASE_URL"):
        cfg["models"][0]["base_url"] = os.environ["CROWSNEST_LLM_BASE_URL"]
    for check in cfg.get("checks", []):
        check["path"] = str(EXAMPLE / check["path"])  # pinned code stays where it is
    (tmp_path / "runtime.yaml").write_text(yaml.safe_dump(cfg))
    shutil.copytree(EXAMPLE / "agents", tmp_path / "agents")
    _evaluate_and_sign_off(tmp_path, "reconciliation-analyst")
    _evaluate_and_sign_off(tmp_path, "reconciliation-reviewer")
    shared = tmp_path / "workspaces" / "shared" / "revenue-recon-synthetic"
    shared.mkdir(parents=True)
    for name in ("invoices.csv", "payments.csv"):
        shutil.copy(EXAMPLE / "data" / name, shared / name)
    return tmp_path


def test_autonomous_reconciliation(project, capsys):
    code = main(["run", str(EXAMPLE / "task.yaml"), "-c", str(project / "runtime.yaml"), "--json"])
    out = capsys.readouterr().out
    result = json.loads(out)
    task_id = result["task_id"]
    events = [
        json.loads(line)
        for line in (project / "results" / f"{task_id}.events.jsonl").read_text().splitlines()
    ]
    types = [e["event_type"] for e in events]

    # Keep the evidence for humans regardless of outcome.
    evidence = ROOT / "var" / "live" / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    shutil.copy(project / "results" / f"{task_id}.result.json", evidence)
    shutil.copy(project / "results" / f"{task_id}.events.jsonl", evidence)

    assert code == 0, f"task did not complete: {result.get('failure_report')}"
    assert result["status"] == "completed" and result["validation_status"] == "passed"

    # It planned, discovered tools, retrieved data, and used its isolated terminal.
    assert "plan.created" in types and "tools.discovered" in types
    discovered = next(e for e in events if e["event_type"] == "tools.discovered")["payload"]
    assert {"terminal.exec", "terminal.python", "workspace.read"} <= set(discovered["tools"])
    succeeded = [a["tool"] for a in result["action_ledger"] if a["outcome"] == "succeeded"]
    assert {"terminal.exec", "terminal.python"} & set(succeeded), "never used its terminal"
    assert {"workspace.read", "workspace.list", "terminal.exec", "terminal.python"} & set(succeeded)

    # Real provider usage was recorded for every model call.
    responded = [e["payload"] for e in events if e["event_type"] == "model.responded"]
    assert responded and all(p["usage"]["source"] == "provider" for p in responded)
    assert all(p["provider_model"] == "Qwen/Qwen3-8B" for p in responded)

    # Validation ran every stage: files read by the runtime, the reference check,
    # and the independent reviewer (ADR-43).
    final = result["validation_evidence"][-1]
    assert final["passed"] and final["stages"][:3] == ["deliverables", "files", "checks"]
    assert [(c["id"], c["passed"]) for c in final["checks"]] == [("reconciliation.reference", True)]
    assert final["reviewer"] == "reconciliation-reviewer@v1"
    manifest = {a["name"]: a for a in result["artifacts"]}
    assert set(manifest) == {"reconciliation_summary", "report_path"}

    # The figures match a third, independent calculation done here. The summary is
    # the content of the file the agent's code wrote, as the runtime read it.
    expected = expected_reconciliation(EXAMPLE / "data")
    summary = result["deliverables"]["reconciliation_summary"]
    task_dir = project / "workspaces" / "tasks" / task_id
    assert isinstance(summary, dict)
    for key in ("total_invoiced", "total_received", "net_difference"):
        assert money(summary[key]) == expected[key].quantize(CENT), key
    reported = {}
    for d in summary["discrepancies"]:
        reported[d["invoice_id"]] = money(d["difference"])
    assert set(reported) == set(expected["differences"])
    for inv, diff in expected["differences"].items():
        assert reported[inv] == diff.quantize(CENT), inv

    # The report survived the worker; the worker did not.
    released = next(e for e in events if e["event_type"] == "environment.released")
    assert "reconciliation_report.md" in released["payload"]["retained_outputs"]
    import hashlib

    copy_ = project / "workspaces" / manifest["report_path"]["retained"]
    assert hashlib.sha256(copy_.read_bytes()).hexdigest() == manifest["report_path"]["sha256"]
    assert next(task_dir.rglob("reconciliation_report.md")).read_text().strip()
    left = subprocess.run(
        ["docker", "ps", "-aq", "--filter", f"label=io.crowsnest.runtime.task_id={task_id}"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert left == ""
    assert "Authorization" not in json.dumps(events)
