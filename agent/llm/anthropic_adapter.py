"""Anthropic Messages API adapter."""

from __future__ import annotations

import os
from typing import Any

from agent.llm.base import LLMAdapter, LLMResponse, ToolCall, ToolSpec

DEFAULT_MODEL = "claude-sonnet-5"


class AnthropicAdapter(LLMAdapter):
    provider = "anthropic"

    def __init__(self, model: str = "", max_tokens: int = 4096, api_key: str | None = None):
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - import guard
            raise RuntimeError(
                "anthropic SDK not installed. Run `uv sync --all-extras`."
            ) from exc
        self.model = model or DEFAULT_MODEL
        self.max_tokens = max_tokens
        self._client = anthropic.Anthropic(api_key=api_key or os.environ["ANTHROPIC_API_KEY"])

    def complete(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None = None,
    ) -> LLMResponse:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": system,
            "messages": messages,
        }
        if tools:
            kwargs["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": t.input_schema}
                for t in tools
            ]
        response = self._client.messages.create(**kwargs)
        text_parts, calls = [], []
        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                calls.append(ToolCall(id=block.id, name=block.name, arguments=dict(block.input)))
        return LLMResponse(
            text="\n".join(text_parts).strip(),
            tool_calls=calls,
            tokens_in=response.usage.input_tokens,
            tokens_out=response.usage.output_tokens,
            stop_reason=response.stop_reason or "",
        )
