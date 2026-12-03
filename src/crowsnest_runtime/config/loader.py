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
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from ..adapters.openai_compat import OpenAICompatibleConfig
from ..core.contracts import SideEffect, SideEffectLevel, TaskContract
from ..execution.spec import ResourceLimits
from ..policy.gate import GlobalPolicy
from ..registry.definitions import AgentDefinition, InMemoryRegistry

CONFIG_SCHEMA_VERSION = 1


class ConfigError(Exception):
    """A configuration file is missing, unreadable or invalid."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PolicyConfig(_Strict):
    max_side_effect: SideEffect = SideEffectLevel.EXECUTE
    denied_tools: frozenset[str] = frozenset()

    def to_global_policy(self) -> GlobalPolicy:
        return GlobalPolicy(max_side_effect=self.max_side_effect, denied_tools=self.denied_tools)


class ExecutionConfig(_Strict):
    """Isolated workers (ADR-36). Hardening is fixed in code and not configurable."""

    backend: Literal["none", "docker"] = "none"
    image: str = "crowsnest-runtime-worker:latest"
    workspace_root: str = "../var/workspaces"
    # "uid:gid" for workers; default is the (non-root) user running the runtime.
    user: str | None = Field(default=None, pattern=r"^[1-9][0-9]*:[1-9][0-9]*$")
    command_timeout_seconds: int = Field(default=60, ge=1, le=3_600)
    max_output_chars: int = Field(default=20_000, ge=1_000, le=1_000_000)
    limits: ResourceLimits = ResourceLimits()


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
    # Credential id -> name of an environment variable of the runtime process.
    # Values are never written in config files. Replaced by Vault in Crows Nest.
    credentials: dict[str, str] = Field(default_factory=dict)
    models: list[ModelEntry] = Field(default_factory=list)
    # Where the CLI stores results and event logs, relative to this file.
    results_dir: str = "../var/results"
    service: ServiceConfig = ServiceConfig()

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
    def _env_names_only(cls, v: dict[str, str]) -> dict[str, str]:
        import re

        for cred_id, var in v.items():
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
    evaluation_evidence: str = Field(min_length=1)
    note: str = ""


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

    Definitions with an activation record are evaluated, approved and activated;
    the others stay drafts.
    """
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
                at = (
                    act.approved_at
                    if act.approved_at.tzinfo
                    else act.approved_at.replace(tzinfo=UTC)
                )
                registry.record_evaluation(
                    defn.name,
                    defn.version,
                    passed=True,
                    evidence_ref=act.evaluation_evidence,
                    at=at,
                )
                registry.approve(
                    defn.name, defn.version, approver=act.approved_by, at=at, note=act.note
                )
                registry.activate(defn.name, defn.version)
        except Exception as exc:  # RegistryError and friends
            raise ConfigError(f"{path}: {exc}") from None
        loaded.append(entry)
    return loaded


class LoadedConfig(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    runtime: RuntimeConfig
    base_dir: Path
    registry: InMemoryRegistry
    agents: list[AgentFile]
    global_policy: GlobalPolicy

    def resolve(self, relative: str) -> Path:
        return (self.base_dir / relative).resolve()

    def build_environment(self):
        """Return a configured environment provider, or ``None`` without a backend."""
        from ..execution.docker import DockerBackend
        from ..execution.environment import ContainerEnvironmentProvider
        from ..execution.workspace import WorkspaceManager

        ex = self.runtime.execution
        if ex.backend == "none":
            return None
        return ContainerEnvironmentProvider(
            DockerBackend(),
            WorkspaceManager(self.resolve(ex.workspace_root)),
            image=ex.image,
            limits=ex.limits,
            user=ex.user,
            command_timeout_s=ex.command_timeout_seconds,
            max_output=ex.max_output_chars,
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
        out = []
        for entry in self.agents:
            if entry.activation is not None and entry.agent.model not in served:
                out.append(f"{entry.agent.name}@v{entry.agent.version} -> {entry.agent.model}")
        return out

    def build_runtime(self, events, broker=None):
        """The agent runtime with everything configured here."""
        from ..core.loop import AgentRuntime

        broker = broker or self.build_credential_broker()
        return AgentRuntime(
            registry=self.registry,
            models=self.build_model_router(broker),
            skills=self.build_skills(),
            environment=self.build_environment(),
            events=events,
            global_policy=self.global_policy,
        )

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
        from ..adapters.credentials import EnvCredentialBroker

        return EnvCredentialBroker(self.runtime.credentials)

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
    registry = InMemoryRegistry()
    agents: list[AgentFile] = []
    if runtime.agents_dir:
        agents = load_agents_into(registry, path.parent / runtime.agents_dir)
    return LoadedConfig(
        runtime=runtime,
        base_dir=path.parent.resolve(),
        registry=registry,
        agents=agents,
        global_policy=runtime.policy.to_global_policy(),
    )
