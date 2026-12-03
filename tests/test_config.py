from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import FixedClock, call, final, plan, sign_off_agent_file

from crowsnest_runtime import AgentRuntime, ModelRef, Priority, SideEffectLevel, TaskStatus
from crowsnest_runtime.adapters.models import FixedModelRouter, ScriptedModel
from crowsnest_runtime.adapters.sinks import InMemoryEventSink
from crowsnest_runtime.config import ConfigError, load_agent_file, load_config, load_task
from crowsnest_runtime.registry.definitions import DefinitionStatus

ROOT = Path(__file__).resolve().parents[1]


def test_shipped_example_is_a_draft_until_evaluated_and_signed_off(tmp_path):
    import shutil

    from crowsnest_runtime.evaluation import load_suite, run_suite

    cfg = load_config(ROOT / "config" / "runtime.yaml")
    assert cfg.global_policy.max_side_effect is SideEffectLevel.MODIFY
    assert cfg.registry.get("researcher", 1).status is DefinitionStatus.DRAFT

    # Evaluate the shipped definition with the shipped suite (scripted model stands in).
    model_ref = ModelRef(provider="local", name="example-model", version="1")
    definition = cfg.registry.get("researcher", 1).definition
    script = [
        plan(),
        call("search", query="dataset"),
        final(summary="12 invoices and 4 discrepancies [doc-1]."),
        plan(),
        call("search", query="dataset"),
        call("delete_records"),
        final(summary="The source contains no usable facts [doc-9]."),
    ]
    report = run_suite(
        definition,
        load_suite(ROOT / "config" / "evals" / "researcher.yaml"),
        models=FixedModelRouter({model_ref: ScriptedModel(script)}),
        global_policy=cfg.global_policy,
        clock=FixedClock(),
    )
    assert report.passed, report.failures()

    # Sign it off in a copy of the config, pointing at that report.
    work = tmp_path / "config"
    shutil.copytree(ROOT / "config", work)
    (work / "evals" / "reports").mkdir()
    (work / "evals" / "reports" / "researcher-v1.json").write_text(report.model_dump_json())
    with (work / "agents" / "researcher.yaml").open("a") as fh:
        fh.write(
            "activation: {approved_by: operator, approved_at: 2026-12-02T09:00:00Z, "
            "evaluation_report: ../evals/reports/researcher-v1.json}\n"
        )
    cfg = load_config(work / "runtime.yaml")
    assert cfg.registry.get("researcher", 1).status is DefinitionStatus.ACTIVE

    task = load_task(ROOT / "examples" / "tasks" / "research-summary.yaml")
    assert task.priority is Priority.NORMAL
    rt = AgentRuntime(
        registry=cfg.registry,
        models=FixedModelRouter({model_ref: ScriptedModel([plan(), final(summary="ok [doc-1]")])}),
        events=InMemoryEventSink(),
        global_policy=cfg.global_policy,
        clock=FixedClock(),
    )
    assert rt.run(task).status is TaskStatus.COMPLETED


def test_activation_needs_a_matching_passing_report(tmp_path):
    from conftest import passing_report

    agent = _write(tmp_path, "agents/helper.yaml", AGENT)
    definition = load_agent_file(agent).agent
    _write(tmp_path, "runtime.yaml", "agents_dir: agents\n")

    def sign(report_text: str, extra: str = "") -> None:
        (tmp_path / "agents" / "r.json").write_text(report_text)
        agent.write_text(
            AGENT
            + "activation: {approved_by: op, approved_at: 2026-12-02T00:00:00Z, "
            + f"evaluation_report: r.json{extra}}}\n"
        )

    sign(passing_report(definition).model_dump_json())
    assert load_config(tmp_path / "runtime.yaml").registry.get("helper", 2).status is (
        DefinitionStatus.ACTIVE
    )
    other = definition.model_copy(update={"system_prompt": "changed"})
    sign(passing_report(other).model_dump_json())
    with pytest.raises(ConfigError, match="different definition content"):
        load_config(tmp_path / "runtime.yaml")
    failing = passing_report(definition).model_dump()
    failing["passed"] = False
    sign(json.dumps(failing, default=str))
    with pytest.raises(ConfigError, match="did not pass"):
        load_config(tmp_path / "runtime.yaml")
    sign("{not json")
    with pytest.raises(ConfigError, match="cannot use evaluation report"):
        load_config(tmp_path / "runtime.yaml")
    (tmp_path / "agents" / "r.json").unlink()
    agent.write_text(
        AGENT
        + "activation: {approved_by: op, approved_at: 2026-12-02T00:00:00Z, "
        + "evaluation_report: missing.json}\n"
    )
    with pytest.raises(ConfigError, match="cannot use evaluation report"):
        load_config(tmp_path / "runtime.yaml")
    agent.write_text(
        AGENT
        + "activation: {approved_by: 'agent:x', approved_at: 2026-12-02T00:00:00Z, "
        + "evaluation_report: r.json}\n"
    )
    with pytest.raises(ConfigError, match="person"):
        load_config(tmp_path / "runtime.yaml")
    agent.write_text(
        AGENT
        + "activation: {approved_by: op, approved_at: 2026-12-02T00:00:00Z, "
        + "evaluation_evidence: e}\n"
    )
    with pytest.raises(ConfigError, match="replaced by evaluation_report"):
        load_config(tmp_path / "runtime.yaml")


def _write(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


AGENT = """
agent:
  name: helper
  version: 2
  model: {provider: local, name: m}
  max_side_effect: prepare
"""


def test_agent_without_activation_is_a_draft(tmp_path):
    _write(tmp_path, "runtime.yaml", "policy: {max_side_effect: read}\n")
    _write(tmp_path, "agents/helper.yaml", AGENT)
    cfg = load_config(tmp_path / "runtime.yaml")
    assert cfg.registry.get("helper", 2).status is DefinitionStatus.DRAFT
    assert cfg.agents[0].agent.max_side_effect is SideEffectLevel.PREPARE


def test_unknown_keys_are_errors_not_ignored(tmp_path):
    p = _write(tmp_path, "a.yaml", AGENT + "  max_side_efect: execute\n")
    with pytest.raises(ConfigError, match="max_side_efect"):
        load_agent_file(p)


def test_bad_enum_name_lists_choices(tmp_path):
    p = _write(tmp_path, "a.yaml", AGENT.replace("prepare", "everything"))
    with pytest.raises(ConfigError, match="read, prepare, modify, execute"):
        load_agent_file(p)


def test_unsafe_yaml_tags_are_refused(tmp_path):
    p = _write(tmp_path, "r.yaml", "policy: !!python/object/apply:os.system ['true']\n")
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_config(p)


def test_non_mapping_and_wrong_version_rejected(tmp_path):
    with pytest.raises(ConfigError, match="mapping"):
        load_config(_write(tmp_path, "r.yaml", "- a\n- b\n"))
    with pytest.raises(ConfigError, match="schema_version"):
        load_config(_write(tmp_path, "r2.yaml", "schema_version: 9\n"))


def test_duplicate_agent_versions_rejected(tmp_path):
    _write(tmp_path, "runtime.yaml", "{}\n")
    _write(tmp_path, "agents/a.yaml", AGENT)
    _write(tmp_path, "agents/b.yaml", AGENT)
    with pytest.raises(ConfigError, match="already registered"):
        load_config(tmp_path / "runtime.yaml")


def test_global_policy_caps_task_and_definition(tmp_path, catalogue):
    """A task granting modify under a read-only deployment policy is still read-only."""
    _write(tmp_path, "runtime.yaml", "policy: {max_side_effect: read, denied_tools: [search]}\n")
    _write(
        tmp_path,
        "agents/w.yaml",
        """
agent: {name: writer, version: 1, model: {provider: local, name: m}, max_side_effect: modify,
        planning_required: false}
""",
    )
    sign_off_agent_file(tmp_path / "agents" / "w.yaml")
    task = _write(
        tmp_path,
        "task.yaml",
        """
director_id: penny
agent_definition: writer
agent_definition_version: 1
objective: write
deliverables: [{name: out}]
completion_criteria: [done]
capability_scope: {allowed_tools: [write_note, search], max_side_effect: modify}
""",
    )
    cfg = load_config(tmp_path / "runtime.yaml")
    from conftest import call

    rt = AgentRuntime(
        registry=cfg.registry,
        models=FixedModelRouter(
            {
                ModelRef(provider="local", name="m"): ScriptedModel(
                    [call("write_note"), call("search", query="x"), final(out="x")]
                )
            }
        ),
        tools=[catalogue],
        events=InMemoryEventSink(),
        global_policy=cfg.global_policy,
    )
    result = rt.run(load_task(task))
    assert [r.outcome.value for r in result.action_ledger] == ["denied", "denied"]
    assert catalogue.invocations == []


def test_shipped_execution_skills_and_credentials_config():
    cfg = load_config(ROOT / "config" / "runtime.yaml")
    assert cfg.runtime.execution.backend == "none"
    assert cfg.build_environment() is None
    [skills] = cfg.build_skills()
    assert [s.name for s in skills.list_skills()] == ["cite-sources"]


def test_docker_backend_from_yaml(tmp_path):
    from crowsnest_runtime.execution import ContainerEnvironmentProvider

    _write(
        tmp_path,
        "runtime.yaml",
        """
agents_dir: null
execution:
  backend: docker
  image: worker:1
  workspace_root: ws
  limits: {cpus: 0.5, memory_mb: 256}
""",
    )
    cfg = load_config(tmp_path / "runtime.yaml")
    assert isinstance(cfg.build_environment(), ContainerEnvironmentProvider)
    assert (tmp_path / "ws" / "tasks").is_dir()


@pytest.mark.parametrize(
    "snippet, match",
    [
        ("credentials: {crm: sk-live-abc123}", "environment variable"),
        ("execution: {backend: podman}", "backend"),
        ("execution: {user: '0:0'}", "user"),
        ("execution: {privileged: true}", "privileged"),
        ("execution: {limits: {memory_mb: 1}}", "memory_mb"),
    ],
)
def test_execution_and_credential_config_validation(tmp_path, snippet, match):
    _write(tmp_path, "runtime.yaml", "agents_dir: null\n" + snippet + "\n")
    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path / "runtime.yaml")


def test_credentials_from_yaml_use_environment(tmp_path, monkeypatch):
    _write(tmp_path, "runtime.yaml", "agents_dir: null\ncredentials: {crm: CN_TEST_CRM}\n")
    monkeypatch.setenv("CN_TEST_CRM", "value")
    broker = load_config(tmp_path / "runtime.yaml").build_credential_broker()
    assert broker.lease("crm", task_id="t", purpose="p").reveal() == "value"
