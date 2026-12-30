"""Standalone command-line interface.

    crowsnest-runtime agents    [-c runtime.yaml]
    crowsnest-runtime validate  [-c runtime.yaml] [--task FILE ...] [--check-models]
    crowsnest-runtime run TASK  [-c runtime.yaml] [--json]
    crowsnest-runtime show RESULT|TASK_ID [-c runtime.yaml] [--json] [--events]

Durable execution service (ADR-38):

    crowsnest-runtime submit TASK [--director]       queue a task, print its id
    crowsnest-runtime work [--once] [--max N]        run queued tasks
    crowsnest-runtime tasks [--status S]             list tasks in the store
    crowsnest-runtime pause|cancel TASK_ID [--immediate]
    crowsnest-runtime resume TASK_ID [--extra-steps N] [--extra-tool-calls N] [--extra-tokens N]
    crowsnest-runtime resolve TASK_ID SEQ succeeded|failed --by NAME --note TEXT
    crowsnest-runtime priority TASK_ID low|normal|high|urgent
    crowsnest-runtime approvals                      calls waiting for a person
    crowsnest-runtime questions                      questions agents asked people
    crowsnest-runtime answer TASK_ID SEQ --by NAME --text ANSWER
    crowsnest-runtime approve|deny TASK_ID SEQ --by NAME --note TEXT

Crows Nest service (ADR-41):

    crowsnest-runtime serve [--workers N]            intake, workers and Backbone publishing
    crowsnest-runtime publish                        publish pending events to Backbone once
    crowsnest-runtime status [--json]                queue, escalations, publishing lag
    crowsnest-runtime prune [--apply]                apply retention windows (dry run by default)
    crowsnest-runtime backup FILE                    consistent online copy of the state database
    crowsnest-runtime checks list|digest [PATH]      registered deterministic validators

Agent definitions (ADR-40):

    crowsnest-runtime definitions list|show NAME VERSION
    crowsnest-runtime definitions evaluate NAME VERSION --suite FILE [--out REPORT] [--by NAME]
    crowsnest-runtime definitions propose FILE --by NAME [--rationale TEXT]       (store)
    crowsnest-runtime definitions approve|reject NAME VERSION --by NAME --note TEXT (store)
    crowsnest-runtime definitions activate|retire NAME VERSION --by NAME [--note TEXT] (store)

Exit codes: 0 success/completed, 1 failed or invalid, 2 paused (needs a director),
3 cancelled.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any
from uuid import UUID

from .adapters.sinks import FanOutEventSink, InMemoryEventSink, JsonlEventSink
from .config import ConfigError, load_config, load_task
from .core.contracts import Priority, Result, TaskStatus
from .state import SchemaTooNew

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


def _table(rows: list[tuple[str, ...]]) -> None:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        _out("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip())


def _definition_rows(cfg: Any) -> list[tuple[Any, str]]:
    """(definition, status) for every known definition, from files or the store."""
    if cfg.runtime.registry.source == "store":
        return [(r.definition, r.status.value) for r in cfg.registry.list()]
    return [
        (e.agent, cfg.registry.get(e.agent.name, e.agent.version).status.value) for e in cfg.agents
    ]


def cmd_agents(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    served = {m.ref for m in cfg.runtime.models}
    rows = [("AGENT", "VERSION", "ROLE", "STATUS", "MODEL", "ENDPOINT")]
    for a, status in _definition_rows(cfg):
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
    _table(rows)
    return 0


# ------------------------------------------------------------------- validate


def _integration_problems(cfg: Any) -> list[str]:
    integ = cfg.runtime.integration
    out: list[str] = []
    if integ.intake is not None:
        if not integ.intake.accept_tasks:
            _out(
                "note: integration.intake.accept_tasks is off: installed, not activated; "
                "every new task is refused (ADR-47)"
            )
        elif not integ.intake.directors:
            out.append("integration.intake has no directors: every request would be rejected")
        if integ.intake.accept_remote_approvals:
            _out(
                "warning: integration.intake.accept_remote_approvals is on. Backbone "
                "deliveries are not authenticated, so anyone who can reach the intake "
                "endpoint could approve gated actions (ADR-41)"
            )
        if integ.intake.host not in ("127.0.0.1", "localhost", "::1"):
            _out(
                f"note: intake listens on {integ.intake.host}; restrict it to the Backbone "
                "delivery network"
            )
    if integ.backbone is not None and not integ.backbone.publish:
        _out(
            "note: integration.backbone.publish is off: Backbone connectivity only, "
            "nothing is published (ADR-49)"
        )
    if integ.backbone is not None and integ.backbone.connectivity is not None:
        ep = integ.backbone.endpoint
        missing = [
            f
            for f in (ep.ca_file, ep.client_cert_file, ep.client_key_file)
            if not os.access(f, os.R_OK)
        ]
        if missing:
            _out(
                f"note: {len(missing)} Backbone TLS file(s) not readable here; the connectivity "
                "check reports 'misconfigured' until they are rendered"
            )
    caps = integ.capabilities
    if caps is not None and caps.tools and caps.broker is None:
        _out("note: no Broker configured; capability calls are not Broker-authorised")
    return out


def _governance_problems(cfg: Any) -> list[str]:
    from .registry.definitions import AgentRole, DefinitionUnavailable

    out = []
    ref = cfg.runtime.validation.validator
    reviewing = sorted(
        n for n, rc in cfg.runtime.policy.risk_classes.items() if rc.independent_review
    )
    if ref is None:
        if reviewing:
            _out(
                f"note: risk class(es) {reviewing} require independent review but no "
                "validation.validator is configured; such tasks will be rejected"
            )
        return out
    try:
        validator = cfg.registry.resolve_active(ref.name, ref.version)
    except DefinitionUnavailable as exc:
        return [f"validation.validator: {exc}"]
    if validator.role is not AgentRole.VALIDATOR:
        out.append(f"validation.validator {ref.name} v{ref.version} is not a validator")
    return out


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
    problems += _governance_problems(cfg)
    problems += _integration_problems(cfg)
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
    runtime = cfg.build_runtime(FanOutEventSink(JsonlEventSink(events_path), InMemoryEventSink()))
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


def _task_id(ref: str) -> UUID:
    try:
        return UUID(ref)
    except ValueError:
        raise ConfigError(f"{ref} is not a task id") from None


def cmd_show(args: argparse.Namespace) -> int:
    path = Path(args.result)
    events: list[dict[str, Any]] = []
    if path.is_file():
        result = Result.model_validate_json(path.read_text(encoding="utf-8"))
        events_file = path.with_name(path.name.replace(".result.json", ".events.jsonl"))
    else:
        task_id = _task_id(args.result)
        cfg = load_config(args.config)
        candidate = cfg.resolve(cfg.runtime.results_dir) / f"{task_id}.result.json"
        events_file = candidate.with_name(f"{task_id}.events.jsonl")
        if candidate.is_file():
            result = Result.model_validate_json(candidate.read_text(encoding="utf-8"))
        else:
            # Not a direct run: look in the execution service's store.
            store = cfg.build_store()
            try:
                record = store.get(task_id)
                events = [e.model_dump(mode="json") for e in store.events(task_id)]
            except Exception:  # noqa: BLE001
                raise ConfigError(f"no stored result for task {task_id}") from None
            finally:
                store.close()
            if record.result is None:
                _out(f"task:        {record.task_id}\nstatus:      {record.status.value}")
                return 0
            result = record.result
    if args.json:
        _out(result.model_dump_json(indent=2))
    else:
        _print_result(result)
    if args.events:
        if not events and events_file.is_file():
            lines = events_file.read_text(encoding="utf-8").splitlines()
            events = [json.loads(line) for line in lines]
        if events:
            _out("\nevents:")
            for e in events:
                _out(f"  {e['sequence']:>3}  {e['timestamp']}  {e['event_type']}")
    return EXIT.get(result.status, 1)


# -------------------------------------------------------------------- service


def _service(args: argparse.Namespace, *, runtime: bool = False):
    from .service import ExecutionService, StoreEventSink

    cfg = load_config(args.config)
    store = cfg.build_store()
    rt = cfg.build_runtime(StoreEventSink(store)) if runtime else None
    return ExecutionService(
        store,
        rt,  # type: ignore[arg-type]
        settings=cfg.service_settings(),
        worker_id=getattr(args, "worker_id", None),
    )


def _print_record(rec: Any) -> None:
    reason = f" ({rec.status_reason})" if rec.status_reason else ""
    _out(
        f"{rec.task_id}  {rec.status.value}{reason}  priority={rec.priority.name.lower()}  "
        f"{rec.contract.agent_definition}@v{rec.contract.agent_definition_version}"
    )


def cmd_submit(args: argparse.Namespace) -> int:
    task = load_task(args.task)
    svc = _service(args)
    cfg = load_config(args.config)
    cfg.registry.get(task.agent_definition, task.agent_definition_version)
    rec = svc.submit(task, "director" if args.director else "standard")
    svc.store.close()
    _out(str(rec.task_id))
    return 0


def cmd_work(args: argparse.Namespace) -> int:
    svc = _service(args, runtime=True)
    try:
        done = svc.drain(1 if args.once else args.max)
    finally:
        svc.store.close()
    for rec in done:
        _print_record(rec)
    if not done:
        _err("nothing to run")
    return 0


def cmd_tasks(args: argparse.Namespace) -> int:
    svc = _service(args)
    status = TaskStatus(args.status) if args.status else None
    for rec in svc.store.list_tasks(status):
        _print_record(rec)
    svc.store.close()
    return 0


def _control(args: argparse.Namespace, action) -> int:
    from .state import StoreError

    svc = _service(args)
    try:
        rec = action(svc, _task_id(args.task_id))
    except StoreError as exc:
        _err(f"error: {exc}")
        return 1
    finally:
        svc.store.close()
    if rec is not None:
        _print_record(rec)
    return 0


def cmd_pause(args: argparse.Namespace) -> int:
    return _control(args, lambda svc, tid: svc.pause(tid))


def cmd_cancel(args: argparse.Namespace) -> int:
    return _control(args, lambda svc, tid: svc.cancel(tid, immediate=args.immediate))


def cmd_resume(args: argparse.Namespace) -> int:
    from .state import BudgetExtension

    try:
        ext = BudgetExtension(args.extra_steps, args.extra_tool_calls, args.extra_tokens)
    except ValueError as exc:
        _err(f"error: {exc}")
        return 1
    return _control(args, lambda svc, tid: svc.resume(tid, ext))


def cmd_priority(args: argparse.Namespace) -> int:
    level = Priority[args.level.upper()]
    return _control(args, lambda svc, tid: svc.reprioritise(tid, level))


def cmd_questions(args: argparse.Namespace) -> int:
    svc = _service(args)
    try:
        pending = svc.store.pending_inputs()
    finally:
        svc.store.close()
    if not pending:
        _out("no questions are waiting for an answer")
        return 0
    for task_id, action in pending:
        _out(f"{task_id}  #{action.record.sequence}  {_short(action.output, 600)}")
    return 0


def cmd_answer(args: argparse.Namespace) -> int:
    def answer(svc, tid):
        stored = svc.answer(tid, args.sequence, args.text, by=args.by)
        _out(f"action {stored.record.sequence} answered")
        _out(f"resume the task to continue: crowsnest-runtime resume {tid}")
        return None

    return _control(args, answer)


def _publishes(cfg: Any) -> bool:
    """True when the configuration publishes to Backbone (not just checks connectivity)."""
    backbone = cfg.runtime.integration.backbone
    return backbone is not None and backbone.publish


def _integration_parts(cfg: Any, store: Any):
    """Publisher and delivery handler for the configured integration (or None)."""
    integ = cfg.runtime.integration
    publisher = handler = None
    if _publishes(cfg):
        from .integration.backbone import BackbonePublisher

        publisher = BackbonePublisher(integ.backbone, store, broker=cfg.build_credential_broker())
    if integ.intake is not None:
        from .integration.intake import DeliveryHandler

        handler = DeliveryHandler(store, integ.intake)
    return publisher, handler


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["error"] = self.formatException(record.exc_info)[-2_000:]
        return json.dumps(entry)


def _configure_logging(fmt: str) -> None:
    handler = logging.StreamHandler()
    if fmt == "json":
        handler.setFormatter(_JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = cfg.build_store()
    try:
        stats = store.stats()
    finally:
        store.close()
    # The worker daemon, checked once by this process (ADR-48). A new process is not
    # bound to an engine id, so only reachability and mode are checked here; the
    # serving process's /ready also reports a changed daemon.
    execution = None
    environment = cfg.build_environment()
    if environment is not None and hasattr(environment, "verify_daemon"):
        from .execution.health import ExecutionHealth

        execution = ExecutionHealth(environment).probe()
        stats["execution"] = execution.as_dict()
    # One exit status for both output formats: monitors read it, not the text (P6-01).
    attention = (
        stats["uncertain_actions"]
        or stats["publish_failures"]
        or stats["expired_leases"]
        or (execution is not None and not execution.available)
    )
    exit_code = 1 if attention else 0
    if args.json:
        _out(json.dumps(stats, indent=2))
        return exit_code
    tasks = ", ".join(f"{k} {v}" for k, v in stats["tasks"].items() if v) or "none"
    _out(f"tasks:              {tasks}")
    _out(f"oldest queued:      {stats['oldest_queued_seconds']:.0f}s")
    _out(f"expired leases:     {stats['expired_leases']}")
    _out(f"awaiting approval:  {stats['awaiting_approval']}")
    _out(f"awaiting answers:   {stats['awaiting_input']}")
    _out(f"uncertain actions:  {stats['uncertain_actions']}")
    lag = stats["publish_lag"]
    _out(f"backbone lag:       {'not publishing' if lag is None else f'{lag} event(s)'}")
    _out(f"publish failures:   {stats['publish_failures']}")
    if execution is not None:
        _out(f"execution:          {execution.state} ({execution.detail[:120]})")
    return exit_code


def cmd_prune(args: argparse.Namespace) -> int:
    """Apply the retention windows from ``retention:`` (dry run unless --apply)."""
    import shutil
    import time as _time
    from datetime import UTC, datetime, timedelta

    cfg = load_config(args.config)
    ret = cfg.runtime.retention
    now = datetime.now(UTC)

    def before(days: int | None):
        return None if days is None else now - timedelta(days=days)

    if all(v is None for v in ret.model_dump().values()):
        _out("no retention windows are configured (retention: in runtime.yaml); nothing to do")
        return 0
    store = cfg.build_store()
    try:
        removed_dirs = removed_files = removed_inputs = 0
        if ret.outputs_days is not None:
            cutoff = before(ret.outputs_days)
            finished = {
                str(r.task_id)
                for st in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED)
                for r in store.list_tasks(st)
                if r.updated_at < cutoff
            }
            tasks_root = cfg.resolve(cfg.runtime.execution.workspace_root) / "tasks"
            if tasks_root.is_dir():
                for d in tasks_root.iterdir():
                    if d.is_dir() and not d.is_symlink() and d.name in finished:
                        removed_dirs += 1
                        if args.apply:
                            shutil.rmtree(d)
            # Input snapshots (ADR-46) are the evidence the outputs were validated
            # against: same window, finished tasks only (a paused task still needs its own).
            inputs_root = cfg.resolve(cfg.runtime.execution.workspace_root) / "inputs"
            if inputs_root.is_dir():
                for d in inputs_root.iterdir():
                    # A staging directory is a capture that never completed.
                    task = d.name.removeprefix(".staging-")[:36]
                    if d.is_dir() and not d.is_symlink() and task in finished:
                        removed_inputs += 1
                        if args.apply:
                            shutil.rmtree(d)
            results = cfg.resolve(cfg.runtime.results_dir)
            if results.is_dir():
                limit = _time.time() - ret.outputs_days * 86_400
                for f in results.glob("*.json*"):
                    if f.is_file() and not f.is_symlink() and f.stat().st_mtime < limit:
                        removed_files += 1
                        if args.apply:
                            f.unlink()
        counts = store.prune(
            checkpoints_before=before(ret.checkpoints_days),
            events_before=before(ret.events_days),
            tasks_before=before(ret.tasks_days),
            inbox_before=before(ret.inbox_days),
            publishing=_publishes(cfg),
            apply=args.apply,
        )
    finally:
        store.close()
    verb = "removed" if args.apply else "would remove"
    parts = [f"{n} {k}" for k, n in counts.items()]
    parts += [
        f"{removed_dirs} task output dir(s)",
        f"{removed_inputs} input snapshot dir(s)",
        f"{removed_files} result file(s)",
    ]
    _out(f"{verb}: " + ", ".join(parts))
    if not args.apply:
        _out("dry run: pass --apply to delete")
    return 0


def cmd_checks(args: argparse.Namespace) -> int:
    """List registered checks, or print the digest to pin a check directory (ADR-43)."""
    from .validation.checks import CheckRegistryError, directory_digest

    if args.action == "digest":
        if not args.path:
            raise ConfigError("checks digest needs a directory")
        try:
            _out(directory_digest(Path(args.path)))
        except (CheckRegistryError, OSError) as exc:
            raise ConfigError(str(exc)) from None
        return 0
    cfg = load_config(args.config)
    if not cfg.checks.ids():
        _out("no checks are registered (checks: in runtime.yaml)")
        return 0
    rules = {f"risk class {n}": rc.checks for n, rc in cfg.runtime.policy.risk_classes.items()} | {
        f"agent {n}": a.checks for n, a in cfg.runtime.validation.agents.items()
    }
    for check_id in cfg.checks.ids():
        c = cfg.checks.get(check_id)
        required = [where for where, ids in rules.items() if check_id in ids]
        _out(f"{c.id} v{c.version}  sha256:{c.digest[:16]}  {c.description}")
        _out(f"    code {c.code_dir}  command {' '.join(c.command)}")
        _out(f"    required by: {', '.join(required) if required else 'tasks that name it'}")
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    """Consistent online copy of the state database (SQLite backup API)."""
    import sqlite3

    cfg = load_config(args.config)
    if cfg.runtime.service.store.backend != "sqlite":
        raise ConfigError("backup supports the sqlite store only")
    source = cfg.resolve(cfg.runtime.service.store.path)
    if not source.is_file():
        raise ConfigError(f"no database at {source}")
    target = Path(args.file).resolve()
    if target.exists():
        raise ConfigError(f"{target} already exists; choose a new file")
    if target == source:
        raise ConfigError("the backup must not overwrite the database")
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
        ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
        versions = [r[0] for r in dst.execute("SELECT version FROM schema_migrations ORDER BY 1")]
    finally:
        src.close()
        dst.close()
    os.chmod(target, 0o600)
    if ok != "ok":
        _err(f"backup integrity check failed: {ok}")
        return 1
    _out(f"backup written to {target} (schema {versions[-1] if versions else 'none'})")
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = cfg.build_store()
    try:
        publisher, _ = _integration_parts(cfg, store)
        if publisher is None:
            raise ConfigError(
                "integration.backbone is not configured to publish (missing, or publish: false)"
            )
        count = publisher.flush()
        failures = store.publish_failures(publisher.CURSOR)
    finally:
        store.close()
    _out(f"published {count} event(s)")
    for position, event_id, error in failures[-10:]:
        _out(f"  refused #{position} {event_id}: {error}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import signal

    from .integration.intake import make_server
    from .integration.server import RuntimeServer
    from .service import ExecutionService, StoreEventSink

    _configure_logging(args.log_format)
    cfg = load_config(args.config)
    store = cfg.build_store()
    runtime = cfg.build_runtime(StoreEventSink(store), store=store)
    services = [
        ExecutionService(
            store,
            runtime,
            settings=cfg.service_settings(),
            worker_id=f"{args.worker_id or 'serve'}-{i}",
        )
        for i in range(args.workers)
    ]
    svc = cfg.runtime.service
    if args.workers > svc.max_concurrent:
        _err(
            f"note: {args.workers} workers but service.max_concurrent is {svc.max_concurrent} "
            f"({svc.reserved_for_directors} reserved for directors); extra workers stay idle"
        )
    publisher, handler = _integration_parts(cfg, store)
    from .integration.metrics import ProcessMetrics, render

    # ADR-48: one execution probe for readiness, workers and intake, against the
    # same provider (and so the same bound daemon) the workers use.
    health = None
    environment = runtime.environment
    if environment is not None and hasattr(environment, "verify_daemon"):
        from .execution.health import ExecutionHealth

        probe = cfg.runtime.execution.readiness
        health = ExecutionHealth(
            environment, interval_s=probe.probe_seconds, max_age_s=probe.max_age_seconds
        )
        for service in services:
            service.execution_available = health.available
            service.execution_probe = lambda h=health: h.probe().available
        if handler is not None:
            handler.set_execution(health.status)

    # ADR-49: the Backbone connectivity check. Reported, never a readiness gate.
    backbone_check = None
    backbone_cfg = cfg.runtime.integration.backbone
    if backbone_cfg is not None and backbone_cfg.connectivity is not None:
        from .integration.connectivity import BackboneConnectivity

        backbone_check = BackboneConnectivity(backbone_cfg.endpoint, backbone_cfg.connectivity)

    process_metrics = ProcessMetrics()
    intake = None
    if handler is not None:

        def readiness() -> tuple[bool, dict[str, Any]]:
            try:
                store.list_tasks(TaskStatus.RUNNING)
                store_ok = True
            except Exception:  # noqa: BLE001
                store_ok = False
            details: dict[str, Any] = {"store": "ok" if store_ok else "unavailable"}
            ok = store_ok
            if health is not None:
                status = health.status()
                details["execution"] = status.as_dict()
                ok = ok and status.available
            if backbone_check is not None:
                # Reported only: a Backbone outage does not make the runtime unready.
                details["backbone"] = backbone_check.status().as_dict()
            return ok, details

        intake = make_server(
            handler,
            cfg.runtime.integration.intake,
            readiness=readiness,
            metrics=lambda: render(
                store.stats(),
                process_metrics,
                execution=health.status() if health is not None else None,
                deferred=sum(s.deferred for s in services),
                backbone=backbone_check.status() if backbone_check is not None else None,
            ),
        )
    server = RuntimeServer(
        services,
        intake_server=intake,
        publisher=publisher,
        poll_seconds=args.poll_seconds,
        metrics=process_metrics,
    )

    def on_signal(signum, _frame):
        if server.stopping.is_set():
            _err("stopping immediately")
            os._exit(130)
        _err("stopping: finishing running tasks (signal again to exit now)")
        server.stop()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    where = (
        f"intake on {cfg.runtime.integration.intake.host}:"
        f"{intake.server_address[1]}{cfg.runtime.integration.intake.path}"
        if intake is not None
        else "no intake"
    )
    execution = "no execution environment"
    if health is not None:
        # The first probe binds the runtime to the verified daemon before any worker
        # starts. An unavailable daemon is not fatal: the runtime stays unready and
        # recovers on its own when the daemon is back (ADR-48).
        health.start()
        first = health.status()
        execution = f"execution {first.state}"
    connectivity = ""
    if backbone_check is not None:
        backbone_check.start()
        connectivity = f", backbone {backbone_check.status().state} ({backbone_check.endpoint})"
    _err(
        f"serving: {args.workers} worker(s), {where}, "
        f"backbone publishing {'on' if publisher else 'off'}{connectivity}, {execution}"
    )
    server.start()
    try:
        while not server.stopping.wait(0.5):
            pass
        server.join()
    finally:
        if health is not None:
            health.stop()
        if backbone_check is not None:
            backbone_check.stop()
        store.close()
    return 0


def cmd_approvals(args: argparse.Namespace) -> int:
    svc = _service(args)
    try:
        pending = svc.store.pending_approvals()
    finally:
        svc.store.close()
    if not pending:
        _out("no calls are waiting for approval")
        return 0
    for task_id, action in pending:
        r = action.record
        _out(f"{task_id}  #{r.sequence} {r.tool} [{r.side_effect.name}]  {r.detail}")
        _out(f"    arguments: {_short(action.arguments, 600)}")
    return 0


def _decide(args: argparse.Namespace, approved: bool) -> int:
    def decide(svc, tid):
        fn = svc.approve if approved else svc.deny
        stored = fn(tid, args.sequence, by=args.by, note=args.note)
        _out(
            f"action {stored.record.sequence} ({stored.record.tool}): {stored.record.outcome.value}"
        )
        _out(f"resume the task to continue: crowsnest-runtime resume {tid}")
        return None

    return _control(args, decide)


def cmd_approve(args: argparse.Namespace) -> int:
    return _decide(args, True)


def cmd_deny(args: argparse.Namespace) -> int:
    return _decide(args, False)


# ---------------------------------------------------------------- definitions


def _store_registry(cfg: Any) -> Any:
    if cfg.runtime.registry.source != "store":
        raise ConfigError(
            "this command needs the durable registry: set registry.source: store in runtime.yaml"
        )
    return cfg.registry


def _print_definition(record: Any) -> None:
    d = record.definition
    _out(f"definition:  {d.name} v{d.version} ({d.role.value})")
    _out(f"status:      {record.status.value}")
    _out(f"digest:      {record.digest}")
    _out(f"model:       {d.model}")
    _out(f"proposed by: {record.proposed_by}")
    if record.rationale:
        _out(f"rationale:   {record.rationale}")
    ev = record.latest_evaluation
    if ev is not None:
        verdict = "passed" if ev.passed else "failed"
        _out(
            f"evaluation:  {verdict} ({ev.suite}, {len(ev.cases)} case(s), "
            f"{ev.security_cases} security)"
        )
        for f in ev.failures()[:10]:
            _out(f"  - {f}")


def cmd_definitions(args: argparse.Namespace) -> int:
    from .registry.definitions import RegistryError
    from .state import StoreError

    cfg = load_config(args.config)
    action = args.action
    try:
        if action == "list":
            rows = [("AGENT", "VERSION", "ROLE", "STATUS", "MODEL")]
            for d, status in _definition_rows(cfg):
                rows.append((d.name, str(d.version), d.role.value, status, str(d.model)))
            _table(rows)
            return 0
        if action == "evaluate":
            return _evaluate(cfg, args)
        if action == "propose":
            from .config import load_agent_file

            entry = load_agent_file(args.file)
            if entry.activation is not None:
                raise ConfigError("remove the activation block: approval is a separate step")
            rec = _store_registry(cfg).propose(
                entry.agent, proposed_by=args.by, rationale=args.rationale or ""
            )
            _print_definition(rec)
            return 0
        reg = _store_registry(cfg) if action != "show" else None
        if action == "show":
            if cfg.runtime.registry.source == "store":
                _print_definition(cfg.registry.get(args.name, args.version))
                _out("history:")
                for h in cfg.registry.history(args.name, args.version):
                    note = f": {h.note}" if h.note else ""
                    _out(f"  {h.at:%Y-%m-%d %H:%M:%S}  {h.action} by {h.actor}{note}")
            else:
                entry = cfg.registry.get(args.name, args.version)
                _out(f"definition:  {args.name} v{args.version}")
                _out(f"status:      {entry.status.value}")
                if entry.evaluation is not None:
                    _out(f"evaluation:  {entry.evaluation.evidence_ref}")
                if entry.approval is not None:
                    _out(f"approved by: {entry.approval.approver}")
            return 0
        if action == "approve":
            rec = reg.approve(args.name, args.version, approver=args.by, note=args.note)
        elif action == "reject":
            rec = reg.reject(args.name, args.version, by=args.by, note=args.note)
        elif action == "activate":
            rec = reg.activate(args.name, args.version, by=args.by, note=args.note or "")
        else:
            rec = reg.retire(args.name, args.version, by=args.by, note=args.note or "")
        _print_definition(rec)
        return 0
    except (StoreError, RegistryError) as exc:
        _err(f"error: {exc}")
        return 1


def _evaluate(cfg: Any, args: argparse.Namespace) -> int:
    from .evaluation import SuiteError, load_suite, run_suite

    if cfg.runtime.registry.source == "store":
        record = cfg.registry.get(args.name, args.version)
        definition = record.definition
    else:
        definition = cfg.registry.get(args.name, args.version).definition
    try:
        suite = load_suite(args.suite)
    except SuiteError as exc:
        raise ConfigError(str(exc)) from None
    _err(
        f"evaluating {definition.name} v{definition.version} with {suite.name} "
        f"({len(suite.cases)} case(s)) on {definition.model}"
    )
    report = run_suite(
        definition,
        suite,
        models=cfg.build_model_router(),
        global_policy=cfg.global_policy,
        environment=(
            (lambda root: cfg.build_environment(root))
            if cfg.runtime.execution.backend != "none"
            else None
        ),
        workspace_dir=cfg.resolve(cfg.runtime.execution.workspace_root) / "evaluations",
        checks=cfg.checks,
    )
    out = (
        Path(args.out)
        if args.out
        else (
            cfg.resolve(cfg.runtime.results_dir)
            / "evaluations"
            / f"{definition.name}-v{definition.version}-{report.finished_at:%Y%m%dT%H%M%S}.json"
        )
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    for case in report.cases:
        mark = "pass" if case.passed else "FAIL"
        _out(f"  [{mark}] {case.name} {list(case.tags)}")
    for f in report.failures():
        _out(f"    - {f}")
    if report.provider_models:
        _out(f"provider model(s): {', '.join(report.provider_models)}")
    _out(f"{'passed' if report.passed else 'failed'}; report: {out}")
    if cfg.runtime.registry.source == "store":
        cfg.registry.record_evaluation(report, recorded_by=args.by or "evaluation-runner")
        _out("recorded against the draft in the registry")
    return 0 if report.passed else 1


def cmd_resolve(args: argparse.Namespace) -> int:
    def resolve(svc, tid):
        stored = svc.resolve(tid, args.sequence, args.outcome, resolved_by=args.by, note=args.note)
        _out(
            f"action {stored.record.sequence} ({stored.record.tool}): {stored.record.outcome.value}"
        )
        return None

    return _control(args, resolve)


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

    p = with_config(sub.add_parser("submit", help="queue a task in the execution service"))
    p.add_argument("task", help="task YAML file")
    p.add_argument("--director", action="store_true", help="use reserved director capacity")
    p.set_defaults(func=cmd_submit)

    p = with_config(sub.add_parser("work", help="run queued tasks as a worker"))
    p.add_argument("--once", action="store_true", help="run at most one task")
    p.add_argument("--max", type=int, default=None, help="run at most N tasks")
    p.add_argument("--worker-id", default=None)
    p.set_defaults(func=cmd_work)

    p = with_config(sub.add_parser("tasks", help="list tasks in the store"))
    p.add_argument("--status", choices=[s.value for s in TaskStatus])
    p.set_defaults(func=cmd_tasks)

    for name, func, text in (
        ("pause", cmd_pause, "pause a task at its next step boundary"),
        ("cancel", cmd_cancel, "cancel a task"),
    ):
        p = with_config(sub.add_parser(name, help=text))
        p.add_argument("task_id")
        if name == "cancel":
            p.add_argument(
                "--immediate", action="store_true", help="stop before any further action"
            )
        p.set_defaults(func=func)

    p = with_config(sub.add_parser("resume", help="resume a paused task"))
    p.add_argument("task_id")
    p.add_argument("--extra-steps", type=int, default=0)
    p.add_argument("--extra-tool-calls", type=int, default=0)
    p.add_argument("--extra-tokens", type=int, default=0)
    p.set_defaults(func=cmd_resume)

    p = with_config(
        sub.add_parser("resolve", help="record the real outcome of an uncertain action")
    )
    p.add_argument("task_id")
    p.add_argument("sequence", type=int)
    p.add_argument("outcome", choices=["succeeded", "failed"])
    p.add_argument("--by", required=True, help="who established the outcome")
    p.add_argument("--note", required=True, help="evidence for the outcome")
    p.set_defaults(func=cmd_resolve)

    p = with_config(sub.add_parser("questions", help="list questions agents asked people"))
    p.set_defaults(func=cmd_questions)

    p = with_config(sub.add_parser("answer", help="answer an agent's question"))
    p.add_argument("task_id")
    p.add_argument("sequence", type=int)
    p.add_argument("--by", required=True, help="the person answering")
    p.add_argument("--text", required=True, help="the answer")
    p.set_defaults(func=cmd_answer)

    p = with_config(sub.add_parser("serve", help="run as a Crows Nest service"))
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--worker-id", default=None)
    p.add_argument("--poll-seconds", type=float, default=1.0)
    p.add_argument("--log-format", choices=("text", "json"), default="text")
    p.set_defaults(func=cmd_serve)

    p = with_config(sub.add_parser("prune", help="apply retention windows (dry run by default)"))
    p.add_argument("--apply", action="store_true", help="actually delete")
    p.set_defaults(func=cmd_prune)

    p = with_config(sub.add_parser("checks", help="registered deterministic validators"))
    p.add_argument("action", choices=("list", "digest"))
    p.add_argument("path", nargs="?", help="check directory (digest)")
    p.set_defaults(func=cmd_checks)

    p = with_config(sub.add_parser("backup", help="consistent online copy of the state database"))
    p.add_argument("file")
    p.set_defaults(func=cmd_backup)

    p = with_config(
        sub.add_parser("status", help="operational status (exit 1 if attention needed)")
    )
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = with_config(sub.add_parser("publish", help="publish pending events to Backbone once"))
    p.set_defaults(func=cmd_publish)

    p = with_config(sub.add_parser("approvals", help="list calls waiting for a person"))
    p.set_defaults(func=cmd_approvals)

    for name, func, text in (
        ("approve", cmd_approve, "approve a call that is waiting"),
        ("deny", cmd_deny, "deny a call that is waiting"),
    ):
        p = with_config(sub.add_parser(name, help=text))
        p.add_argument("task_id")
        p.add_argument("sequence", type=int)
        p.add_argument("--by", required=True, help="the person deciding")
        p.add_argument("--note", required=True, help="why")
        p.set_defaults(func=func)

    d = sub.add_parser("definitions", help="agent definitions: evaluate, approve, activate")
    dsub = d.add_subparsers(dest="action", required=True)
    p = with_config(dsub.add_parser("list"))
    for action in ("show", "approve", "reject", "activate", "retire", "evaluate"):
        p = with_config(dsub.add_parser(action))
        p.add_argument("name")
        p.add_argument("version", type=int)
        if action == "evaluate":
            p.add_argument("--suite", required=True, help="evaluation suite YAML")
            p.add_argument("--out", help="where to write the report")
            p.add_argument("--by", help="who ran it (recorded in store mode)")
        elif action != "show":
            p.add_argument("--by", required=True, help="the person deciding")
            p.add_argument("--note", required=action in ("approve", "reject"), default="")
    p = with_config(dsub.add_parser("propose"))
    p.add_argument("file", help="agent definition YAML (no activation block)")
    p.add_argument("--by", required=True)
    p.add_argument("--rationale", default="")
    d.set_defaults(func=cmd_definitions)

    p = with_config(sub.add_parser("priority", help="change a task's priority"))
    p.add_argument("task_id")
    p.add_argument("level", choices=[p.name.lower() for p in Priority])
    p.set_defaults(func=cmd_priority)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (ConfigError, SchemaTooNew) as exc:
        _err(f"error: {exc}")
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
