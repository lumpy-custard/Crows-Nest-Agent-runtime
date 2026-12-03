"""Crows Nest service capabilities as runtime tools (FR05, FR12, FR19, ADR-41).

Operators declare which service capabilities an agent may be offered, for
example Librarian retrieval (``librarian.claim.search``, READ) or staging a
memory candidate for Brain (``librarian.candidate.propose``, PREPARE). Each
becomes a tool governed by the runtime's policy gate like any other: scope,
side-effect ceiling, risk-class approval, arguments validated against the
declared schema.

A call follows the Crows Nest pattern used by the Interface Agent:

1. if a Broker is configured, ``POST {broker}/v1/authorize`` for exactly this
   capability; a denial stops the call;
2. ``POST {service}/v1/capabilities/{capability}/invoke`` with
   ``{"capability", "input", "trace_id"}``, trace propagation headers and the
   Broker decision headers.

Endpoints come only from configuration. Service output reaches the agent as
untrusted data. Credentials (bearer tokens, client keys, Broker tokens) stay in
this adapter: they never reach the model, events or workers.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..core.contracts import SideEffect, SideEffectLevel
from ..core.ports import CredentialBroker, ToolOutcomeUnknown, ToolResult, ToolSpec
from ..core.schema import check_schema
from .http import EndpointConfig, JsonHttpClient, ServiceError

_ID = r"^[a-z0-9]+([._-][a-z0-9]+)*$"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class BrokerConfig(_Strict):
    endpoint: EndpointConfig
    # The runtime's own principal and agent identity as declared in Broker policy.
    principal_id: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)


class CapabilityTool(_Strict):
    tool: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_.:-]+$")
    service: str = Field(pattern=_ID)
    capability: str = Field(pattern=_ID)
    description: str = Field(min_length=1, max_length=2_000)
    side_effect: SideEffect = SideEffectLevel.READ
    # False for calls whose effect cannot safely be repeated: an unclear outcome
    # then escalates to a person instead of being retried (ADR-14).
    idempotent: bool = True
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})
    data_classifications: tuple[str, ...] = ("internal_operational_data",)
    # Some services accept {"actor": {...}} in the invocation body; Librarian does not.
    include_actor: bool = False
    timeout_seconds: float | None = Field(default=None, gt=0, le=3_600)

    @field_validator("input_schema")
    @classmethod
    def _schema(cls, v: dict[str, Any]) -> dict[str, Any]:
        check_schema(v)
        if v.get("type") != "object":
            raise ValueError("input_schema must describe an object")
        return v


class CapabilitiesConfig(_Strict):
    services: dict[str, EndpointConfig] = Field(default_factory=dict)
    broker: BrokerConfig | None = None
    tools: tuple[CapabilityTool, ...] = ()
    workload_id: str = "service/agent-runtime"

    @model_validator(mode="after")
    def _consistent(self) -> CapabilitiesConfig:
        names = [t.tool for t in self.tools]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ValueError(f"duplicate capability tool names: {dupes}")
        missing = sorted({t.service for t in self.tools} - set(self.services))
        if missing:
            raise ValueError(f"tools refer to unknown services: {missing}")
        return self


def _task_of(idempotency_key: str) -> str:
    return idempotency_key.rsplit(":", 1)[0]


class ServiceCapabilityTools:
    """A tool provider for configured Crows Nest service capabilities."""

    def __init__(
        self,
        config: CapabilitiesConfig,
        broker: CredentialBroker | None = None,
        *,
        trace_for: Callable[[str], str] | None = None,
        clients: dict[str, JsonHttpClient] | None = None,
        broker_client: JsonHttpClient | None = None,
    ) -> None:
        self._cfg = config
        self._tools = {t.tool: t for t in config.tools}
        self._clients = clients or {
            name: JsonHttpClient(ep, broker, purpose=f"capability:{name}")
            for name, ep in config.services.items()
        }
        self._broker_client = broker_client
        if config.broker is not None and broker_client is None:
            self._broker_client = JsonHttpClient(
                config.broker.endpoint, broker, purpose="broker-authorize"
            )
        # Maps a task id to the trace id used for that task's correlation.
        self._trace_for = trace_for or (lambda task_id: task_id)

    def list_tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name=t.tool,
                description=t.description,
                side_effect=t.side_effect,
                idempotent=t.idempotent,
                input_schema=t.input_schema,
            )
            for t in self._cfg.tools
        ]

    def invoke(self, name: str, arguments: dict[str, Any], idempotency_key: str) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(ok=False, error=f"unknown tool '{name}'")
        task_id = _task_of(idempotency_key)
        trace_id = self._trace_for(task_id)
        headers = {
            "X-Crows-Trace-ID": trace_id,
            "X-Crows-Agent-ID": self._cfg.broker.agent_id if self._cfg.broker else "agent-runtime",
            "X-Crows-Data-Classifications": ",".join(tool.data_classifications),
            "X-Crows-Provenance-Sources": "agent-runtime",
            "Idempotency-Key": idempotency_key,
        }
        denied = self._authorise(tool, trace_id, headers)
        if denied is not None:
            return denied
        body: dict[str, Any] = {
            "capability": tool.capability,
            "input": arguments,
            "trace_id": trace_id,
        }
        if tool.include_actor:
            body["actor"] = {"workload_id": self._cfg.workload_id, "task_id": task_id}
        client = self._clients[tool.service]
        try:
            resp = client.post(f"/v1/capabilities/{tool.capability}/invoke", body, headers=headers)
        except ServiceError as exc:
            if not tool.idempotent:
                # The request may have reached the service: never guess, escalate.
                raise ToolOutcomeUnknown(f"{tool.capability}: {exc}") from None
            return ToolResult(ok=False, error=f"{tool.capability} unavailable: {exc}")
        if 200 <= resp.status < 300:
            data = resp.body
            output = data.get("output", data) if isinstance(data, dict) else data
            return ToolResult(ok=True, output=output)
        detail = resp.body.get("detail", resp.body) if isinstance(resp.body, dict) else resp.body
        error = f"{tool.capability} returned HTTP {resp.status}: {str(detail)[:500]}"
        if resp.status >= 500 and not tool.idempotent:
            raise ToolOutcomeUnknown(error)
        return ToolResult(ok=False, error=error, conflict=resp.status == 409)

    def _authorise(
        self, tool: CapabilityTool, trace_id: str, headers: dict[str, str]
    ) -> ToolResult | None:
        broker = self._cfg.broker
        if broker is None:
            return None
        assert self._broker_client is not None
        request = {
            "principal_id": broker.principal_id,
            "agent_id": broker.agent_id,
            "capability_id": tool.capability,
            "trace_id": trace_id,
            "user_id": None,
            "session_id": None,
            "data_classifications": list(tool.data_classifications),
            "provenance_sources": ["agent-runtime"],
        }
        try:
            resp = self._broker_client.post("/v1/authorize", request)
        except ServiceError as exc:
            return ToolResult(ok=False, error=f"broker unavailable: {exc}")
        decision = resp.body if isinstance(resp.body, dict) else {}
        if resp.status != 200 or decision.get("allowed") is not True:
            reason = decision.get("reason") or decision.get("detail") or f"HTTP {resp.status}"
            return ToolResult(ok=False, error=f"broker denied {tool.capability}: {reason}")
        headers["X-Crows-Broker-Decision-ID"] = str(decision.get("decision_id", ""))
        token = decision.get("authorization_token")
        if isinstance(token, str) and token:
            headers["X-Crows-Broker-Authorization"] = token
        return None


def correlation_lookup(store: Any) -> Callable[[str], str]:
    """Trace id for a task: its correlation id, so service calls join the task's trace."""

    def lookup(task_id: str) -> str:
        try:
            return str(store.get(UUID(task_id)).contract.correlation_id)
        except Exception:  # noqa: BLE001 - unknown task: fall back to the task id
            return task_id

    return lookup
