"""OpenAI Chat Completions adapter.

Translates the neutral content-block format to OpenAI's role/tool_calls shape.
"""

from __future__ import annotations

import json
import os
from typing import Any

from agent.llm.base import LLMAdapter, LLMResponse, ToolCall, ToolSpec

DEFAULT_MODEL = "gpt-4o-mini"


class OpenAIAdapter(LLMAdapter):
    provider = "openai"

    def __init__(self, model: str = "", max_tokens: int = 4096, api_key: str | None = None):
        try:
            import openai
        except ImportError as exc:  # pragma: no cover - import guard
            raise RuntimeError("openai SDK not installed. Run `uv sync --all-extras`.") from exc
        self.model = model or DEFAULT_MODEL
        self.max_tokens = max_tokens
        self._client = openai.OpenAI(api_key=api_key or os.environ["OPENAI_API_KEY"])

    def complete(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None = None,
    ) -> LLMResponse:
        payload: list[dict[str, Any]] = [{"role": "system", "content": system}]
        payload.extend(_to_openai(messages))
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": payload,
            "max_completion_tokens": self.max_tokens,
        }
        if tools:
            kwargs["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.input_schema,
                    },
                }
                for t in tools
            ]
        response = self._client.chat.completions.create(**kwargs)
        choice = response.choices[0]
        calls = [
            ToolCall(
                id=tc.id,
                name=tc.function.name,
                arguments=json.loads(tc.function.arguments or "{}"),
            )
            for tc in (choice.message.tool_calls or [])
        ]
        usage = response.usage
        return LLMResponse(
            text=(choice.message.content or "").strip(),
            tool_calls=calls,
            tokens_in=getattr(usage, "prompt_tokens", None),
            tokens_out=getattr(usage, "completion_tokens", None),
            stop_reason=choice.finish_reason or "",
        )


def _to_openai(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for message in messages:
        blocks = message.get("content", [])
        if message["role"] == "assistant":
            text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
            tool_calls = [
                {
                    "id": b["id"],
                    "type": "function",
                    "function": {"name": b["name"], "arguments": json.dumps(b.get("input", {}))},
                }
                for b in blocks
                if b.get("type") == "tool_use"
            ]
            entry: dict[str, Any] = {"role": "assistant", "content": text or None}
            if tool_calls:
                entry["tool_calls"] = tool_calls
            out.append(entry)
            continue
        results = [b for b in blocks if b.get("type") == "tool_result"]
        if results:
            out.extend(
                {"role": "tool", "tool_call_id": b["tool_use_id"], "content": b["content"]}
                for b in results
            )
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        if text:
            out.append({"role": "user", "content": text})
    return out
