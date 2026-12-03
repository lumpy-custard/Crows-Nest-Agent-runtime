"""Unit tests for contracts, registry, policy and redaction."""

from __future__ import annotations

import ast
from pathlib import Path
from uuid import uuid4

import pytest
from conftest import T0, make_contract, make_definition
from pydantic import ValidationError

from crowsnest_runtime import Deliverable, InMemoryRegistry, Result, TaskStatus
from crowsnest_runtime.core.events import REDACTED, redact
from crowsnest_runtime.policy.gate import validate_arguments
from crowsnest_runtime.registry.definitions import DefinitionUnavailable, RegistryError

# --- contracts ---------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"deliverables": ()},
        {"completion_criteria": ()},
        {"completion_criteria": ("  ",)},
        {"deliverables": (Deliverable(name="a"), Deliverable(name="a"))},
        {"objective": ""},
        {"schema_version": 2},
        {"unexpected_field": 1},
        {"agent_definition_version": 0},
    ],
)
def test_invalid_task_contracts_are_rejected(overrides):
    with pytest.raises(ValidationError):
        make_contract(**overrides)


def test_task_cannot_be_its_own_parent():
    tid = uuid4()
    with pytest.raises(ValidationError, match="own parent"):
        make_contract(task_id=tid, parent_task_id=tid)


def test_contracts_are_immutable():
    c = make_contract()
    with pytest.raises(ValidationError):
        c.objective = "changed"  # type: ignore[misc]


def test_result_invariants():
    with pytest.raises(ValidationError, match="failure_report"):
        Result(task_id=uuid4(), attempt_id=uuid4(), status=TaskStatus.FAILED)
    with pytest.raises(ValidationError, match="passed validation"):
        Result(task_id=uuid4(), attempt_id=uuid4(), status=TaskStatus.COMPLETED)


# --- registry ----------------------------------------------------------------


def test_activation_requires_evaluation_and_approval():
    reg = InMemoryRegistry()
    reg.register(make_definition())
    with pytest.raises(RegistryError, match="approval"):
        reg.activate("researcher", 1)
    reg.approve("researcher", 1, approver="operator", at=T0)
    with pytest.raises(RegistryError, match="evaluation"):
        reg.activate("researcher", 1)
    reg.record_evaluation("researcher", 1, passed=False, evidence_ref="e", at=T0)
    with pytest.raises(RegistryError, match="evaluation"):
        reg.activate("researcher", 1)
    reg.record_evaluation("researcher", 1, passed=True, evidence_ref="e", at=T0)
    reg.activate("researcher", 1)
    assert reg.resolve_active("researcher", 1).name == "researcher"


def test_versions_are_immutable_and_retirement_blocks_use():
    reg = InMemoryRegistry()
    reg.register(make_definition())
    with pytest.raises(RegistryError, match="new version"):
        reg.register(make_definition(system_prompt="changed"))
    reg.retire("researcher", 1)
    with pytest.raises(DefinitionUnavailable, match="retired"):
        reg.resolve_active("researcher", 1)
    with pytest.raises(DefinitionUnavailable, match="not registered"):
        reg.resolve_active("missing", 1)


# --- policy ------------------------------------------------------------------


def test_argument_validation():
    schema = {
        "properties": {"n": {"type": "integer"}, "s": {"type": "string"}},
        "required": ["n"],
        "additionalProperties": False,
    }
    assert validate_arguments(schema, {"n": 1}) is None
    assert "missing" in validate_arguments(schema, {})
    assert "unexpected" in validate_arguments(schema, {"n": 1, "x": 2})
    assert "must be" in validate_arguments(schema, {"n": "1"})
    assert "must be" in validate_arguments(schema, {"n": True})  # bool is not an integer here
    assert validate_arguments({}, {"anything": 1}) is None


# --- redaction ---------------------------------------------------------------


def test_redaction():
    out = redact(
        {
            "api_key": "abc",
            "nested": [{"Authorization": "x"}, "token sk-abcdefghijkl here"],
            "query": "safe",
        }
    )
    assert out["api_key"] == REDACTED
    assert out["nested"][0]["Authorization"] == REDACTED
    assert "sk-abcdefghijkl" not in out["nested"][1]
    assert out["query"] == "safe"


# --- architecture ------------------------------------------------------------

CORE = Path(__file__).resolve().parents[1] / "src" / "crowsnest_runtime" / "core"
ALLOWED_THIRD_PARTY = {"pydantic"}


def test_core_has_no_infrastructure_imports():
    """ADR-19: the core depends only on the stdlib, pydantic and its own package."""
    import sys

    for path in CORE.glob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level > 0:
                continue
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            for name in names:
                top = name.split(".")[0]
                assert top in sys.stdlib_module_names or top in ALLOWED_THIRD_PARTY, (
                    f"{path.name} imports {name}"
                )


def test_redaction_keeps_token_counters():
    out = redact(
        {
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            "max_model_tokens": 5,
            "tokens": 7,
            "tokenizer": "qwen",
            "passed": True,
            "bypass_count": 2,
            "db_password": "x",
            "pass": "x",
            "userPassphrase": "x",
            "token": "x",
            "access_token": "x",
            "refresh-token": "x",
            "apiKey": "x",
            "session_id": "x",
        }
    )
    assert out["usage"] == {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
    assert out["max_model_tokens"] == 5 and out["tokens"] == 7 and out["tokenizer"] == "qwen"
    assert out["passed"] is True and out["bypass_count"] == 2
    for key in (
        "token",
        "access_token",
        "refresh-token",
        "apiKey",
        "session_id",
        "db_password",
        "pass",
        "userPassphrase",
    ):
        assert out[key] == REDACTED, key
