"""Human-readable YAML configuration (ADR-29, ADR-35).

Three kinds of file:

* ``runtime.yaml`` - deployment-wide mandatory policy and where agents live.
* ``agents/*.yaml`` - one versioned agent definition per file.
* task files - a task contract, mainly for local runs and evaluations.

Files are parsed with ``yaml.safe_load`` only (no arbitrary object
construction) and validated by the same strict contracts the runtime uses, so
a typo in a key is an error, not a silently ignored setting.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from ..adapters.openai_compat import OpenAICompatibleConfig
from ..core.contracts import SideEffect, SideEffectLevel, TaskContract
from ..execution.spec import ResourceLimits
from ..policy.gate import DEFAULT_RISK_CLASSES, GlobalPolicy, RiskClass
from ..registry.definitions import AgentDefinition, InMemoryRegistry

CONFIG_SCHEMA_VERSION = 1


class ConfigError(Exception):
    """A configuration file is missing, unreadable or invalid."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _none_or_level(value: Any) -> Any:
    return None if isinstance(value, str) and value.strip().lower() == "none" else value


ApprovalLevel = Annotated[SideEffect | None, BeforeValidator(_none_or_level)]


class RiskClassConfig(_Strict):
    approval_at: ApprovalLevel = None
    independent_review: bool = False
    # Registered checks every result of this class must pass (ADR-43).
    checks: tuple[str, ...] = ()


class PolicyConfig(_Strict):
    max_side_effect: SideEffect = SideEffectLevel.EXECUTE
    denied_tools: frozenset[str] = frozenset()
    # Every call at or above this level waits for a person (ADR-39). "none" disables it.
    approval_at: ApprovalLevel = SideEffectLevel.EXECUTE
    risk_classes: dict[str, RiskClassConfig] = Field(
        default_factory=lambda: {
            name: RiskClassConfig(
                approval_at=rc.approval_at, independent_review=rc.independent_review
            )
            for name, rc in DEFAULT_RISK_CLASSES.items()
        }
    )

    @field_validator("risk_classes")
    @classmethod
    def _class_names(cls, v: dict[str, RiskClassConfig]) -> dict[str, RiskClassConfig]:
        import re

        if not v:
            raise ValueError("at least one risk class is required")
        bad = [k for k in v if not re.fullmatch(r"[a-z][a-z0-9_-]*", k)]
        if bad:
            raise ValueError(f"invalid risk class name(s) {bad}")
        return v

    def to_global_policy(self, agent_rules: dict[str, Any] | None = None) -> GlobalPolicy:
        from ..policy.gate import AgentValidationRule

        return GlobalPolicy(
            agent_rules=tuple(
                (
                    name,
                    AgentValidationRule(
                        checks=tuple(rule.checks), independent_review=rule.independent_review
                    ),
                )
                for name, rule in sorted((agent_rules or {}).items())
            ),
            max_side_effect=self.max_side_effect,
            denied_tools=self.denied_tools,
            approval_at=self.approval_at,
            risk_classes=tuple(
                (
                    name,
                    RiskClass(
                        approval_at=rc.approval_at,
                        independent_review=rc.independent_review,
                        checks=tuple(rc.checks),
                    ),
                )
                for name, rc in sorted(self.risk_classes.items())
            ),
        )


class IntegrationConfig(_Strict):
    """Crows Nest integration (ADR-41). Everything is off unless configured."""

    # Publish milestones, results, escalations and traces to Backbone.
    backbone: Any = None
    # Receive director requests delivered by Backbone.
    intake: Any = None
    # Crows Nest service capabilities offered to agents as gated tools.
    capabilities: Any = None
    # Offer agents the human.request tool (questions to the requesting person).
    human_requests: bool = True

    @model_validator(mode="before")
    @classmethod
    def _typed(cls, data: Any) -> Any:
        # Imported lazily: the integration package is optional at import time.
        from ..integration.backbone import BackboneConfig
        from ..integration.capabilities import CapabilitiesConfig
        from ..integration.intake import IntakeConfig

        if not isinstance(data, dict):
            return data
        out = dict(data)
        for key, model in (
            ("backbone", BackboneConfig),
            ("intake", IntakeConfig),
            ("capabilities", CapabilitiesConfig),
        ):
            if out.get(key) is not None and not isinstance(out[key], model):
                out[key] = model.model_validate(out[key])
        return out


class RetentionConfig(_Strict):
    """How long finished-task data is kept (Phase 6, ADR-42). ``None`` keeps it forever.

    Applied by ``crowsnest-runtime prune``. Only completed, failed and cancelled
    tasks are affected; anything queued, running or paused is always kept.
    """

    # Model transcripts in checkpoints are the most sensitive record and are only
    # needed to resume, which a finished task cannot.
    checkpoints_days: int | None = Field(default=None, ge=0)
    # The durable audit journal (events) of finished tasks.
    events_days: int | None = Field(default=None, ge=1)
    # Finished tasks with their results, action ledgers, checkpoints and events.
    tasks_days: int | None = Field(default=None, ge=1)
    # Records of Backbone deliveries (used for dedupe; keep longer than redelivery).
    inbox_days: int | None = Field(default=None, ge=1)
    # Retained worker outputs and input snapshots (ADR-46) of finished tasks, and CLI
    # result files.
    outputs_days: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _order(self) -> RetentionConfig:
        t = self.tasks_days
        for name in ("checkpoints_days", "events_days"):
            v = getattr(self, name)
            if t is not None and v is not None and v > t:
                raise ValueError(f"{name} cannot exceed tasks_days")
        return self


class CredentialFile(_Strict):
    file: str = Field(min_length=1)


class RegistryConfig(_Strict):
    """Where active agent definitions come from (ADR-40).

    * ``files``: each agent file's ``activation`` block (a person's sign-off in
      reviewed config) must point to a passing evaluation report for exactly that
      definition.
    * ``store``: the durable registry, managed with ``crowsnest-runtime
      definitions ...`` (propose, evaluate, approve, activate). Agents can propose.
    """

    source: Literal["files", "store"] = "files"


class ValidatorRef(_Strict):
    name: str = Field(min_length=1)
    version: int = Field(ge=1)


class AgentValidationConfig(_Strict):
    """Validation required for every task an agent runs, whatever its risk class."""

    checks: tuple[str, ...] = ()
    independent_review: bool = False


class ValidationConfig(_Strict):
    # The independent reviewer used when a task or its risk class requires review.
    validator: ValidatorRef | None = None
    # Agent name -> validation required for all of its tasks (ADR-43).
    agents: dict[str, AgentValidationConfig] = Field(default_factory=dict)


class CheckDeliverableConfig(_Strict):
    """The parameter names a deliverable the check must examine (ADR-45)."""

    kinds: list[Literal["value", "artifact", "structured"]] = Field(
        default_factory=lambda: ["artifact", "structured"], min_length=1
    )
    media_types: (
        list[Literal["application/json", "text/csv", "text/markdown", "text/plain"]] | None
    ) = None


class CheckInputConfig(_Strict):
    """The parameter names an authoritative validation input (ADR-46): a file in a
    workspace the task grants read-only, snapshotted before the agent runs."""

    max_bytes: int = Field(default=50_000_000, ge=1, le=1_000_000_000)


class CheckParamConfig(_Strict):
    """The operator's rule for one check parameter (ADR-44). A task may choose a
    value only within it; ``fixed`` values cannot be changed at all.
    """

    type: Literal["string", "decimal", "integer", "boolean"] = "string"
    required: bool = False
    default: Any = None
    fixed: Any = None
    enum: list[Any] | None = None
    pattern: str | None = None
    # Decimal strings ("0.005") avoid binary floating point in bounds.
    minimum: str | int | None = None
    maximum: str | int | None = None
    max_length: int = Field(default=1_000, ge=1, le=100_000)
    # The value names a deliverable the check must examine, of these kinds (ADR-45).
    deliverable: CheckDeliverableConfig | None = None
    # The value is "<workspace>/<path>" of an authoritative input (ADR-46).
    input: CheckInputConfig | None = None

    def rule(self):
        from decimal import Decimal, InvalidOperation

        from ..validation.checks import DeliverableRule, InputRule, ParamRule

        def bound(v: str | int | None) -> Decimal | None:
            if v is None:
                return None
            try:
                d = Decimal(str(v))
            except InvalidOperation:
                raise ValueError(f"{v!r} is not a decimal bound") from None
            if not d.is_finite():
                raise ValueError(f"{v!r} is not a finite bound")
            return d

        return ParamRule(
            type=self.type,
            required=self.required,
            default=self.default,
            fixed=self.fixed,
            enum=None if self.enum is None else tuple(self.enum),
            pattern=self.pattern,
            minimum=bound(self.minimum),
            maximum=bound(self.maximum),
            max_length=self.max_length,
            deliverable=None
            if self.deliverable is None
            else DeliverableRule(
                kinds=tuple(self.deliverable.kinds),
                media_types=None
                if self.deliverable.media_types is None
                else tuple(self.deliverable.media_types),
            ),
            input=None if self.input is None else InputRule(max_bytes=self.input.max_bytes),
        )


class CheckConfig(_Strict):
    """A registered deterministic validator (ADR-43). Its code is pinned by digest:
    ``crowsnest-runtime checks digest <path>`` prints the value for ``sha256``.
    """

    id: str = Field(pattern=r"^[a-z][a-z0-9_-]*(\.[a-z][a-z0-9_-]*)*$", max_length=120)
    version: int = Field(ge=1)
    description: str = ""
    # Directory with the check's code, relative to this file; mounted read-only.
    path: str
    # Run inside the worker image (or ``image``) with the code at /check.
    command: tuple[str, ...] = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    image: str | None = None
    timeout_seconds: int = Field(default=60, ge=1, le=1_800)
    # The parameters tasks may pass and their bounds (ADR-44). A check that
    # declares none accepts none.
    params: dict[
        Annotated[str, StringConstraints(pattern=r"^[a-z_][a-z0-9_]*$", max_length=64)],
        CheckParamConfig,
    ] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _valid_param_rules(self) -> CheckConfig:
        from ..validation.checks import CheckRegistryError

        for name, p in self.params.items():
            try:
                p.rule()
            except (CheckRegistryError, ValueError) as exc:
                raise ValueError(f"params.{name}: {exc}") from None
        return self


class InputEvidenceConfig(_Strict):
    """Limits on a task's input evidence snapshot (ADR-46). Protection itself is not
    configurable: conflicting grants are always refused and snapshots are always
    re-verified before validation."""

    max_file_bytes: int = Field(default=100 * 1024 * 1024, ge=1, le=10 * 1024**3)
    max_total_bytes: int = Field(default=1024**3, ge=1, le=100 * 1024**3)
    max_files: int = Field(default=1000, ge=1, le=100_000)


class ReadinessConfig(_Strict):
    """How often the worker daemon is probed for readiness (ADR-48), and how old a
    verdict may be before it is distrusted (then the runtime reports unready)."""

    probe_seconds: float = Field(default=5, ge=0.2, le=300)
    max_age_seconds: float = Field(default=30, ge=1, le=3_600)

    @model_validator(mode="after")
    def _age_covers_interval(self) -> ReadinessConfig:
        if self.max_age_seconds < self.probe_seconds:
            raise ValueError("readiness.max_age_seconds must be at least probe_seconds")
        return self


class ExecutionConfig(_Strict):
    """Isolated workers (ADR-36). Hardening is fixed in code and not configurable."""

    backend: Literal["none", "docker"] = "none"
    image: str = "crowsnest-runtime-worker:latest"
    workspace_root: str = "../var/workspaces"
    # The worker daemon (ADR-47). rootless: the runtime's own rootless Docker
    # daemon, verified at start; workers run as container root, which that daemon
    # maps to the runtime's unprivileged host user. rootful: workers run as `user`.
    daemon: Literal["rootful", "rootless"] = "rootful"
    # "uid:gid" for workers on a rootful daemon; default is the (non-root) user
    # running the runtime. Not allowed with a rootless daemon.
    user: str | None = Field(default=None, pattern=r"^[1-9][0-9]*:[1-9][0-9]*$")
    command_timeout_seconds: int = Field(default=60, ge=1, le=3_600)
    max_output_chars: int = Field(default=20_000, ge=1_000, le=1_000_000)
    limits: ResourceLimits = ResourceLimits()
    input_evidence: InputEvidenceConfig = InputEvidenceConfig()
    readiness: ReadinessConfig = ReadinessConfig()

    @model_validator(mode="after")
    def _rootless_has_no_worker_user(self) -> ExecutionConfig:
        if self.daemon == "rootless" and self.user is not None:
            raise ValueError(
                "execution.user cannot be set with daemon: rootless "
                "(workers run as container root, mapped to the runtime's own user)"
            )
        return self


class StoreConfig(_Strict):
    """Durable task store (ADR-38). PostgreSQL will be a second backend."""

    backend: Literal["sqlite"] = "sqlite"
    path: str = "../var/state/runtime.db"


class ServiceConfig(_Strict):
    """Execution service: queue, leases and capacity (ADR-10, ADR-38)."""

    store: StoreConfig = StoreConfig()
    lease_seconds: float = Field(default=300, ge=3, le=86_400)
    max_attempts: int = Field(default=3, ge=1, le=100)
    max_concurrent: int = Field(default=2, ge=1, le=1_000)
    reserved_for_directors: int = Field(default=1, ge=0)

    @model_validator(mode="after")
    def _leaves_standard_slot(self) -> ServiceConfig:
        if self.reserved_for_directors >= self.max_concurrent:
            raise ValueError("reserved_for_directors must be less than max_concurrent")
        return self


class ModelEntry(OpenAICompatibleConfig):
    """One approved model endpoint. Agents select it by ``ref`` (provider + name + version)."""

    type: Literal["openai_compatible"] = "openai_compatible"

    def adapter_config(self) -> OpenAICompatibleConfig:
        return OpenAICompatibleConfig(**self.model_dump(exclude={"type"}))


class RuntimeConfig(_Strict):
    schema_version: int = CONFIG_SCHEMA_VERSION
    policy: PolicyConfig = PolicyConfig()
    # Relative paths are resolved against the runtime.yaml file's directory.
    agents_dir: str | None = "agents"
    skills_dir: str | None = None
    execution: ExecutionConfig = ExecutionConfig()
    # Credential id -> where the runtime process finds it: the name of one of its
    # environment variables, or {file: path} for a file rendered by Vault Agent.
    # Values are never written in config files.
    credentials: dict[str, str | CredentialFile] = Field(default_factory=dict)
    models: list[ModelEntry] = Field(default_factory=list)
    # Where the CLI stores results and event logs, relative to this file.
    results_dir: str = "../var/results"
    service: ServiceConfig = ServiceConfig()
    registry: RegistryConfig = RegistryConfig()
    validation: ValidationConfig = ValidationConfig()
    integration: IntegrationConfig = IntegrationConfig()
    retention: RetentionConfig = RetentionConfig()
    # Registered deterministic validators (ADR-43).
    checks: list[CheckConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_references(self) -> RuntimeConfig:
        ids = [c.id for c in self.checks]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"check ids must be unique: {dupes}")
        known = set(ids)
        refs = [
            (f"policy.risk_classes.{n}", rc.checks) for n, rc in self.policy.risk_classes.items()
        ]
        refs += [(f"validation.agents.{n}", a.checks) for n, a in self.validation.agents.items()]
        for where, names in refs:
            missing = sorted(set(names) - known)
            if missing:
                raise ValueError(f"{where} requires unregistered check(s) {missing}")
        return self

    @field_validator("models")
    @classmethod
    def _unique_refs(cls, v: list[ModelEntry]) -> list[ModelEntry]:
        refs = [str(m.ref) for m in v]
        dupes = sorted({r for r in refs if refs.count(r) > 1})
        if dupes:
            raise ValueError(f"model refs must be unique: {dupes}")
        return v

    @field_validator("credentials")
    @classmethod
    def _env_names_only(cls, v: dict[str, Any]) -> dict[str, Any]:
        import re

        for cred_id, var in v.items():
            if isinstance(var, CredentialFile):
                continue
            if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", var):
                raise ValueError(
                    f"credentials.{cred_id} must name an environment variable "
                    "(UPPER_CASE), not contain a secret value"
                )
        return v


class ActivationRecord(_Strict):
    """Human sign-off recorded alongside a definition (ADR-05, ADR-30).

    Present only when a person has approved the definition and its evaluation
    passed. Without it the definition is registered as a draft and cannot run.
    """

    approved_by: str = Field(min_length=1)
    approved_at: datetime
    # Path (relative to the agent file) of a passing evaluation report for exactly
    # this definition, as written by ``crowsnest-runtime definitions evaluate``.
    evaluation_report: str = Field(min_length=1)
    note: str = ""

    @model_validator(mode="before")
    @classmethod
    def _replaced_field(cls, data: Any) -> Any:
        if isinstance(data, dict) and "evaluation_evidence" in data:
            raise ValueError(
                "evaluation_evidence was replaced by evaluation_report: the path of a passing "
                "evaluation report for this definition (crowsnest-runtime definitions evaluate)"
            )
        return data


class AgentFile(_Strict):
    schema_version: int = CONFIG_SCHEMA_VERSION
    agent: AgentDefinition
    activation: ActivationRecord | None = None


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level")
    version = data.get("schema_version", CONFIG_SCHEMA_VERSION)
    if version != CONFIG_SCHEMA_VERSION:
        raise ConfigError(f"{path}: unsupported schema_version {version}")
    return data


def _validate(model: type[BaseModel], data: dict[str, Any], path: Path) -> Any:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        lines = [
            f"  {'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}"
            for err in exc.errors()
        ]
        raise ConfigError(f"{path} is invalid:\n" + "\n".join(lines)) from None


def load_runtime_config(path: str | Path) -> RuntimeConfig:
    p = Path(path)
    return _validate(RuntimeConfig, _read_yaml(p), p)


def load_agent_file(path: str | Path) -> AgentFile:
    p = Path(path)
    return _validate(AgentFile, _read_yaml(p), p)


def load_task(path: str | Path) -> TaskContract:
    p = Path(path)
    data = _read_yaml(p)
    data.pop("schema_version", None)  # file format version, not the task schema
    return _validate(TaskContract, data.get("task", data), p)


def load_agents_into(registry: InMemoryRegistry, directory: str | Path) -> list[AgentFile]:
    """Register every ``*.yaml``/``*.yml`` definition in ``directory`` (sorted by name).

    A definition is activated only if its ``activation`` block names a person and
    points to a passing evaluation report produced for exactly this definition
    (ADR-30, ADR-40). Without the block it stays a draft and cannot run.
    """
    from ..evaluation.report import ReportError, load_report
    from ..state.store import InvalidTransition, require_human

    d = Path(directory)
    if not d.is_dir():
        raise ConfigError(f"agents directory {d} does not exist")
    loaded: list[AgentFile] = []
    for path in sorted([*d.glob("*.yaml"), *d.glob("*.yml")]):
        entry = load_agent_file(path)
        defn, act = entry.agent, entry.activation
        try:
            registry.register(defn)
            if act is not None:
                require_human(act.approved_by, "an activation")
                report_path = (path.parent / act.evaluation_report).resolve()
                report = load_report(report_path)
                problem = report.supports(defn)
                if problem:
                    raise ConfigError(f"{path}: cannot activate: {problem} ({report_path})")
                at = (
                    act.approved_at
                    if act.approved_at.tzinfo
                    else act.approved_at.replace(tzinfo=UTC)
                )
                registry.record_evaluation(
                    defn.name,
                    defn.version,
                    passed=report.passed,
                    evidence_ref=f"{act.evaluation_report}#{report.definition_digest}",
                    at=at,
                )
                registry.approve(
                    defn.name, defn.version, approver=act.approved_by, at=at, note=act.note
                )
                registry.activate(defn.name, defn.version)
        except ConfigError:
            raise
        except (ReportError, InvalidTransition) as exc:
            raise ConfigError(f"{path}: {exc}") from None
        except Exception as exc:  # RegistryError and friends
            raise ConfigError(f"{path}: {exc}") from None
        loaded.append(entry)
    return loaded


class LoadedConfig(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    runtime: RuntimeConfig
    base_dir: Path
    # InMemoryRegistry (files) or SQLiteDefinitionRegistry (store); both resolve actives.
    registry: Any
    agents: list[AgentFile]
    global_policy: GlobalPolicy
    checks: Any = None  # CheckRegistry

    def resolve(self, relative: str) -> Path:
        return (self.base_dir / relative).resolve()

    def build_environment(self, workspace_root: Path | None = None):
        """Return a configured environment provider, or ``None`` without a backend.

        ``workspace_root`` overrides the configured root (evaluation runs use their own).
        """
        from ..core.ports import InputLimits
        from ..execution.docker import DockerBackend
        from ..execution.environment import ContainerEnvironmentProvider
        from ..execution.workspace import WorkspaceManager

        ex = self.runtime.execution
        if ex.backend == "none":
            return None
        return ContainerEnvironmentProvider(
            DockerBackend(),
            WorkspaceManager(workspace_root or self.resolve(ex.workspace_root)),
            image=ex.image,
            limits=ex.limits,
            user=ex.user,
            command_timeout_s=ex.command_timeout_seconds,
            max_output=ex.max_output_chars,
            input_limits=InputLimits(**ex.input_evidence.model_dump()),
            daemon=ex.daemon,
        )

    def build_model_router(self, broker=None):
        """Router over the configured endpoints; each agent can only reach its pinned model."""
        from ..adapters.models import FixedModelRouter
        from ..adapters.openai_compat import OpenAICompatibleModelAdapter

        if broker is None and any(m.api_key_credential for m in self.runtime.models):
            broker = self.build_credential_broker()
        return FixedModelRouter(
            {
                m.ref: OpenAICompatibleModelAdapter(m.adapter_config(), broker=broker)
                for m in self.runtime.models
            }
        )

    def unserved_agents(self) -> list[str]:
        """Active agents whose pinned model has no configured endpoint."""
        served = {m.ref for m in self.runtime.models}
        return [
            f"{d.name}@v{d.version} -> {d.model}"
            for d in self.active_definitions()
            if d.model not in served
        ]

    def build_runtime(self, events, broker=None, *, store=None):
        """The agent runtime with everything configured here.

        ``store`` (optional) lets service calls join each task's trace.
        """
        from ..core.loop import AgentRuntime

        broker = broker or self.build_credential_broker()
        models = self.build_model_router(broker)
        tools: list[Any] = self.build_integration_tools(broker, store=store)
        if self.runtime.registry.source == "store":
            from ..registry.proposals import DefinitionProposalTool

            # Usable only by tasks that are granted it; proposals land as drafts.
            tools.append(DefinitionProposalTool(self.registry))
        return AgentRuntime(
            registry=self.registry,
            models=models,
            tools=tools,
            skills=self.build_skills(),
            environment=self.build_environment(),
            events=events,
            global_policy=self.global_policy,
            validator=self.build_validator(models, events),
            checks=self.checks,
        )

    def build_integration_tools(self, broker=None, *, store=None) -> list[Any]:
        integ = self.runtime.integration
        tools: list[Any] = []
        if integ.human_requests:
            from ..adapters.human import HumanRequestTool

            tools.append(HumanRequestTool())
        if integ.capabilities is not None and integ.capabilities.tools:
            from ..integration.capabilities import ServiceCapabilityTools, correlation_lookup

            tools.append(
                ServiceCapabilityTools(
                    integ.capabilities,
                    broker or self.build_credential_broker(),
                    trace_for=correlation_lookup(store) if store is not None else None,
                )
            )
        return tools

    def build_validator(self, models, events):
        """The independent reviewer, or ``None`` if none is configured."""
        ref = self.runtime.validation.validator
        if ref is None:
            return None
        from ..validation.reviewer import AgentReviewer

        return AgentReviewer(
            registry=self.registry,
            models=models,
            events=events,
            validator_name=ref.name,
            validator_version=ref.version,
            global_policy=self.global_policy,
        )

    def active_definitions(self) -> list[AgentDefinition]:
        if self.runtime.registry.source == "store":
            from ..registry.definitions import DefinitionStatus

            return [
                r.definition for r in self.registry.list() if r.status is DefinitionStatus.ACTIVE
            ]
        return [e.agent for e in self.agents if e.activation is not None]

    def build_definition_registry(self):
        """The durable registry (store mode), opened on the service database."""
        from ..state.definitions import SQLiteDefinitionRegistry

        reg = SQLiteDefinitionRegistry(self.resolve(self.runtime.service.store.path))
        reg.migrate()
        return reg

    def build_store(self):
        """Open (and migrate) the configured durable task store."""
        from ..state import SQLiteTaskStore

        store = SQLiteTaskStore(self.resolve(self.runtime.service.store.path))
        store.migrate()
        return store

    def service_settings(self):
        from ..service import ServiceSettings
        from ..state import Capacity

        svc = self.runtime.service
        return ServiceSettings(
            lease_seconds=svc.lease_seconds,
            max_attempts=svc.max_attempts,
            capacity=Capacity(svc.max_concurrent, svc.reserved_for_directors),
        )

    def build_credential_broker(self):
        from ..adapters.credentials import (
            ChainedCredentialBroker,
            EnvCredentialBroker,
            FileCredentialBroker,
        )

        env = {k: v for k, v in self.runtime.credentials.items() if isinstance(v, str)}
        files = {
            k: str(self.resolve(v.file))
            for k, v in self.runtime.credentials.items()
            if isinstance(v, CredentialFile)
        }
        env_broker, file_broker = EnvCredentialBroker(env), FileCredentialBroker(files)
        return ChainedCredentialBroker(
            {**{k: env_broker for k in env}, **{k: file_broker for k in files}}
        )

    def build_skills(self):
        """Return the skill catalogue from ``skills_dir`` (empty list if unset)."""
        from ..adapters.skills import load_skill_directory

        if not self.runtime.skills_dir:
            return []
        try:
            return [load_skill_directory(self.resolve(self.runtime.skills_dir))]
        except (OSError, ValueError, yaml.YAMLError) as exc:
            raise ConfigError(f"skills: {exc}") from None


def load_config(runtime_yaml: str | Path) -> LoadedConfig:
    """Load ``runtime.yaml`` and the agent definitions it points to."""
    path = Path(runtime_yaml)
    runtime = load_runtime_config(path)
    base = path.parent.resolve()
    agents: list[AgentFile] = []
    registry: Any
    if runtime.registry.source == "store":
        from ..state.definitions import SQLiteDefinitionRegistry

        registry = SQLiteDefinitionRegistry((base / runtime.service.store.path).resolve())
        registry.migrate()
    else:
        registry = InMemoryRegistry()
        if runtime.agents_dir:
            agents = load_agents_into(registry, path.parent / runtime.agents_dir)
    cfg = LoadedConfig(
        runtime=runtime,
        base_dir=base,
        registry=registry,
        agents=agents,
        global_policy=runtime.policy.to_global_policy(runtime.validation.agents),
        checks=_load_checks(runtime, base),
    )
    return cfg


def _load_checks(runtime: RuntimeConfig, base: Path):
    from ..core.ports import CheckUnavailable
    from ..validation.checks import CheckRegistry, CheckRegistryError, CheckSpec

    registry = CheckRegistry()
    for c in runtime.checks:
        try:
            registry.add(
                CheckSpec(
                    id=c.id,
                    version=c.version,
                    digest=c.sha256,
                    code_dir=(base / c.path).resolve(),
                    command=tuple(c.command),
                    description=c.description,
                    image=c.image,
                    timeout_s=c.timeout_seconds,
                    params={n: p.rule() for n, p in c.params.items()},
                )
            )
        except (CheckRegistryError, CheckUnavailable, OSError) as exc:
            raise ConfigError(f"checks.{c.id}: {exc}") from None
    return registry
