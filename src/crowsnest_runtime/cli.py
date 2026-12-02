"""Standalone command-line interface.

    crowsnest-runtime agents    [-c runtime.yaml]
    crowsnest-runtime validate  [-c runtime.yaml] [--task FILE ...] [--check-models]
    crowsnest-runtime run TASK  [-c runtime.yaml] [--json]
    crowsnest-runtime show RESULT|TASK_ID [-c runtime.yaml] [--json] [--events]

Exit codes: 0 success/completed, 1 failed or invalid, 2 paused (needs a director),
3 cancelled.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any
from uuid import UUID

from .adapters.sinks import FanOutEventSink, InMemoryEventSink, JsonlEventSink
from .config import ConfigError, load_config, load_task
from .core.contracts import Result, TaskStatus
from .core.loop import AgentRuntime

DEFAULT_CONFIG = "config/runtime.yaml"
EXIT = {
    TaskStatus.COMPLETED: 0,
    TaskStatus.FAILED: 1,
    TaskStatus.PAUSED: 2,
    TaskStatus.CANCELLED: 3,
}


def _out(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def _err(text: str) -> None:
    sys.stderr.write(text + "\n")


# --------------------------------------------------------------------- agents


def cmd_agents(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    served = {m.ref for m in cfg.runtime.models}
    rows = [("AGENT", "VERSION", "ROLE", "STATUS", "MODEL", "ENDPOINT")]
    for entry in cfg.agents:
        a = entry.agent
        status = cfg.registry.get(a.name, a.version).status.value
        rows.append(
            (
                a.name,
                str(a.version),
                a.role.value,
                status,
                str(a.model),
                "configured" if a.model in served else "missing",
            )
        )
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        _out("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip())
    return 0


# ------------------------------------------------------------------- validate


def cmd_validate(args: argparse.Namespace) -> int:
    problems: list[str] = []
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        _err(f"config: {exc}")
        return 1
    _out(f"config: ok ({len(cfg.agents)} agent(s), {len(cfg.runtime.models)} model endpoint(s))")
    try:
        skills = cfg.build_skills()
        _out(f"skills: ok ({sum(len(s.list_skills()) for s in skills)})")
    except ConfigError as exc:
        problems.append(str(exc))
    for missing in cfg.unserved_agents():
        problems.append(f"active agent has no model endpoint: {missing}")
    try:
        cfg.build_model_router()
        if cfg.runtime.execution.backend != "none":
            cfg.build_environment()
    except Exception as exc:  # noqa: BLE001
        problems.append(f"cannot build runtime components: {exc}")
    for task_path in args.task or []:
        try:
            t = load_task(task_path)
            cfg.registry.get(t.agent_definition, t.agent_definition_version)
            _out(f"task {task_path}: ok")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"task {task_path}: {exc}")
    if args.check_models:
        from .adapters.openai_compat import list_models

        broker = cfg.build_credential_broker()
        for m in cfg.runtime.models:
            try:
                ids = list_models(m.adapter_config(), broker)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"model {m.ref}: unreachable ({exc})")
                continue
            if m.upstream_model not in ids:
                problems.append(f"model {m.ref}: endpoint does not offer '{m.upstream_model}'")
            else:
                _out(f"model {m.ref}: reachable, offers '{m.upstream_model}'")
    for p in problems:
        _err(f"problem: {p}")
    _out("valid" if not problems else f"{len(problems)} problem(s)")
    return 0 if not problems else 1


# ------------------------------------------------------------------------ run


def cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    task = load_task(args.task)
    results = cfg.resolve(cfg.runtime.results_dir)
    results.mkdir(parents=True, exist_ok=True)
    events_path = results / f"{task.task_id}.events.jsonl"
    memory = InMemoryEventSink()
    broker = cfg.build_credential_broker()
    runtime = AgentRuntime(
        registry=cfg.registry,
        models=cfg.build_model_router(broker),
        skills=cfg.build_skills(),
        environment=cfg.build_environment(),
        events=FanOutEventSink(JsonlEventSink(events_path), memory),
        global_policy=cfg.global_policy,
    )
    if not args.json:
        _err(
            f"running task {task.task_id} with "
            f"{task.agent_definition}@v{task.agent_definition_version}"
        )
    result = runtime.run(task)
    result_path = results / f"{task.task_id}.result.json"
    result_path.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
    if args.json:
        _out(result.model_dump_json(indent=2))
    else:
        _print_result(result)
        _out(f"\nresult: {result_path}\nevents: {events_path}")
    return EXIT.get(result.status, 1)


# ----------------------------------------------------------------------- show


def _locate(ref: str, args: argparse.Namespace) -> Path:
    path = Path(ref)
    if path.is_file():
        return path
    try:
        UUID(ref)
    except ValueError:
        raise ConfigError(f"{ref} is neither a result file nor a task id") from None
    cfg = load_config(args.config)
    candidate = cfg.resolve(cfg.runtime.results_dir) / f"{ref}.result.json"
    if not candidate.is_file():
        raise ConfigError(f"no stored result for task {ref}")
    return candidate


def cmd_show(args: argparse.Namespace) -> int:
    path = _locate(args.result, args)
    result = Result.model_validate_json(path.read_text(encoding="utf-8"))
    if args.json:
        _out(result.model_dump_json(indent=2))
    else:
        _print_result(result)
    if args.events:
        events = path.with_name(path.name.replace(".result.json", ".events.jsonl"))
        if events.is_file():
            _out("\nevents:")
            for line in events.read_text(encoding="utf-8").splitlines():
                e = json.loads(line)
                _out(f"  {e['sequence']:>3}  {e['timestamp']}  {e['event_type']}")
    return EXIT.get(result.status, 1)


def _short(value: Any, limit: int = 400) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= limit else text[:limit] + " ..."


def _print_result(r: Result) -> None:
    _out(f"task:        {r.task_id}")
    _out(f"status:      {r.status.value}")
    _out(f"validation:  {r.validation_status.value}")
    u = r.resource_usage
    _out(
        f"usage:       {u.steps} steps, {u.tool_calls} tool calls, {u.model_calls} model calls, "
        f"{u.model_tokens} tokens"
    )
    if r.deliverables:
        _out("deliverables:")
        for k, v in r.deliverables.items():
            _out(f"  {k}: {_short(v)}")
    if r.findings:
        _out("findings:")
        for f in r.findings:
            _out(f"  - {_short(f, 200)}")
    if r.action_ledger:
        _out("actions:")
        for a in r.action_ledger:
            detail = f" ({_short(a.detail, 120)})" if a.detail else ""
            _out(f"  #{a.sequence} {a.tool} [{a.side_effect.name}] {a.outcome.value}{detail}")
    if r.failure_report:
        fr = r.failure_report
        _out(f"stopped:     {fr.reason}: {fr.detail}")
        if fr.uncertain_effects:
            _out(f"uncertain:   {', '.join(fr.uncertain_effects)}")


# ----------------------------------------------------------------------- main


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="crowsnest-runtime", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def with_config(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
        p.add_argument("-c", "--config", default=DEFAULT_CONFIG, help="path to runtime.yaml")
        return p

    p = with_config(sub.add_parser("agents", help="list agent definitions"))
    p.set_defaults(func=cmd_agents)

    p = with_config(sub.add_parser("validate", help="validate configuration and task files"))
    p.add_argument("--task", action="append", help="task file to validate (repeatable)")
    p.add_argument("--check-models", action="store_true", help="contact model endpoints")
    p.set_defaults(func=cmd_validate)

    p = with_config(sub.add_parser("run", help="run a task file and store its result"))
    p.add_argument("task", help="task YAML file")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    p.set_defaults(func=cmd_run)

    p = with_config(sub.add_parser("show", help="inspect a stored result"))
    p.add_argument("result", help="result file or task id")
    p.add_argument("--json", action="store_true")
    p.add_argument("--events", action="store_true", help="also print the event timeline")
    p.set_defaults(func=cmd_show)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as exc:
        _err(f"error: {exc}")
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
