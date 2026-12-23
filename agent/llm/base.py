"""Provider-neutral LLM interface.

The orchestrator only ever sees these types. Provider SDK wiring lives in the
adapter modules, so swapping Anthropic for OpenAI (or for the deterministic
planner used by evals) touches nothing in the agent loop or the policy layer.

Message format is a small subset of the Anthropic content-block shape:
    {"role": "user" | "assistant",
     "content": [ {"type": "text", "text": ...}
                | {"type": "tool_use", "id": ..., "name": ..., "input": {...}}
                | {"type": "tool_result", "tool_use_id": ..., "content": "..."} ]}
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tokens_in: int | None = None
    tokens_out: int | None = None
    stop_reason: str = ""

    def to_assistant_message(self) -> dict[str, Any]:
        content: list[dict[str, Any]] = []
        if self.text:
            content.append({"type": "text", "text": self.text})
        for call in self.tool_calls:
            content.append(
                {"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}
            )
        return {"role": "assistant", "content": content or [{"type": "text", "text": ""}]}


class LLMAdapter(abc.ABC):
    """Anything that can take a system prompt plus history and return a turn."""

    provider: str = "unknown"
    model: str = "unknown"

    @abc.abstractmethod
    def complete(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None = None,
    ) -> LLMResponse: ...

    @property
    def describe(self) -> dict[str, str]:
        return {"provider": self.provider, "model": self.model}


def tool_result_message(results: list[tuple[str, str]]) -> dict[str, Any]:
    """Build the user-side message carrying tool results back to the model."""
    return {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": call_id, "content": content}
            for call_id, content in results
        ],
    }


def text_blocks(message: dict[str, Any]) -> str:
    return "\n".join(
        block.get("text", "")
        for block in message.get("content", [])
        if isinstance(block, dict) and block.get("type") == "text"
    )
