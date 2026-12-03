"""Questions from an agent to a person (FR15, ADR-41).

``human.request`` pauses the task with the question recorded durably. A person
answers through the CLI, or a director relays the answer through Backbone; the
answer then becomes the call's output, shown to the agent as untrusted data.
Asking never grants anything: the answer is information, not authority.
"""

from __future__ import annotations

from typing import Any

from ..core.contracts import SideEffectLevel
from ..core.ports import ToolResult, ToolSpec

HUMAN_REQUEST_TOOL = "human.request"
MAX_QUESTION_CHARS = 2_000


class HumanRequestTool:
    def list_tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name=HUMAN_REQUEST_TOOL,
                description=(
                    "Ask the person who requested this task a question when you cannot "
                    "continue without information only they have. The task waits for the "
                    "answer. Do not use it to ask for permission: actions that need approval "
                    "are paused for approval automatically."
                ),
                side_effect=SideEffectLevel.READ,
                input_schema={
                    "type": "object",
                    "properties": {
                        "question": {"type": "string", "minLength": 1, "maxLength": 2000},
                        "options": {
                            "type": "array",
                            "items": {"type": "string", "maxLength": 200},
                            "maxItems": 10,
                        },
                    },
                    "required": ["question"],
                    "additionalProperties": False,
                },
            )
        ]

    def invoke(self, name: str, arguments: dict[str, Any], idempotency_key: str) -> ToolResult:
        if name != HUMAN_REQUEST_TOOL:
            return ToolResult(ok=False, error=f"unknown tool '{name}'")
        question = str(arguments.get("question", "")).strip()[:MAX_QUESTION_CHARS]
        if not question:
            return ToolResult(ok=False, error="a question is required")
        options = [str(o)[:200] for o in arguments.get("options", [])][:10]
        output: dict[str, Any] = {"question": question}
        if options:
            output["options"] = options
        return ToolResult(ok=True, output=output, awaiting_input=True)
