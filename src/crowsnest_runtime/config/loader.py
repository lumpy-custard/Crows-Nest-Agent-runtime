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
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..core.contracts import SideEffect, SideEffectLevel, TaskContract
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


class RuntimeConfig(_Strict):
    schema_version: int = CONFIG_SCHEMA_VERSION
    policy: PolicyConfig = PolicyConfig()
    # Relative paths are resolved against the runtime.yaml file's directory.
    agents_dir: str | None = "agents"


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
    registry: InMemoryRegistry
    agents: list[AgentFile]
    global_policy: GlobalPolicy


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
        registry=registry,
        agents=agents,
        global_policy=runtime.policy.to_global_policy(),
    )
