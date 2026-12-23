"""Ollama adapter - run the agent against a local model.

Talks to Ollama's native `/api/chat` over httpx, so no extra dependency and no
cloud call. Tool calling works with any model whose Ollama `capabilities`
include `tools` (qwen3, llama3.1, mistral-nemo, ...).

Two settings matter more than they look:

* `num_ctx` - Ollama's default context is small, and this agent's tool schemas
  plus accumulated tool results overflow it quickly. Overflow is silent: the
  oldest messages are dropped and the model forgets what it already did. The
  default here is deliberately large.
* `think` - reasoning models burn a lot of tokens before answering. Off by
  default for latency; `AGENT_OLLAMA_THINK=1` turns it back on, which noticeably
  improves tool choice on small models.
"""

from __future__ import annotations

from typing import Any

import httpx

from agent.llm.base import LLMAdapter, LLMResponse, ToolCall, ToolSpec

DEFAULT_MODEL = "qwen3:8b"
DEFAULT_HOST = "http://127.0.0.1:11434"


class OllamaAdapter(LLMAdapter):
    provider = "ollama"

    def __init__(
        self,
        model: str = "",
        max_tokens: int = 4096,
        host: str = DEFAULT_HOST,
        num_ctx: int = 32768,
        think: bool = False,
        temperature: float = 0.0,
        timeout_s: float = 600.0,
    ) -> None:
        self.model = model or DEFAULT_MODEL
        self.host = host.rstrip("/")
        self.num_ctx = num_ctx
        self.think = think
        self.temperature = temperature
        self.max_tokens = max_tokens
        self._client = httpx.Client(base_url=self.host, timeout=timeout_s)
        self._counter = 0

    def complete(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None = None,
    ) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, *_to_ollama(messages)],
            "stream": False,
            "think": self.think,
            "options": {
                "temperature": self.temperature,
                "num_ctx": self.num_ctx,
                "num_predict": self.max_tokens,
                "seed": 0,
            },
        }
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": _flatten_schema(t.input_schema),
                    },
                }
                for t in tools
            ]

        body = self._post(payload)
        message = body.get("message") or {}
        calls = []
        for raw in message.get("tool_calls") or []:
            function = raw.get("function") or {}
            self._counter += 1
            calls.append(
                ToolCall(
                    id=f"ollama_{self._counter:03d}",
                    name=function.get("name", ""),
                    arguments=_as_dict(function.get("arguments")),
                )
            )
        return LLMResponse(
            text=(message.get("content") or "").strip(),
            tool_calls=calls,
            tokens_in=body.get("prompt_eval_count"),
            tokens_out=body.get("eval_count"),
            stop_reason=body.get("done_reason", ""),
        )

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post("/api/chat", json=payload)
        if response.status_code == 400 and "think" in response.text.lower():
            # Older Ollama, or a model without a thinking mode.
            payload.pop("think", None)
            response = self._client.post("/api/chat", json=payload)
        response.raise_for_status()
        return response.json()


def _as_dict(arguments: Any) -> dict[str, Any]:
    """Ollama usually returns parsed arguments; some models return a JSON string."""
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str):
        import json

        try:
            parsed = json.loads(arguments)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _flatten_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline `$defs`/`$ref` and collapse `anyOf: [T, null]` to T.

    Pydantic emits both for optional fields. Small local models handle the
    expanded form badly - they tend to echo `anyOf` back as a literal value -
    so the schema is simplified before it ever reaches the model.
    """
    defs = schema.get("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(item) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            name = node["$ref"].rsplit("/", 1)[-1]
            return walk(dict(defs.get(name, {})))
        if "anyOf" in node:
            options = [o for o in node["anyOf"] if o.get("type") != "null"]
            merged = walk(options[0]) if len(options) == 1 else {"anyOf": walk(options)}
            if isinstance(merged, dict):
                for key in ("description", "default", "title"):
                    if key in node and key not in merged:
                        merged[key] = node[key]
            return merged
        return {k: walk(v) for k, v in node.items() if k != "$defs"}

    cleaned = walk(schema)
    cleaned.setdefault("type", "object")
    cleaned.setdefault("properties", {})
    return cleaned


def _to_ollama(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    names_by_id = {
        block["id"]: block["name"]
        for message in messages
        if message.get("role") == "assistant"
        for block in message.get("content", [])
        if block.get("type") == "tool_use"
    }
    out: list[dict[str, Any]] = []
    for message in messages:
        blocks = message.get("content", [])
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        if message["role"] == "assistant":
            entry: dict[str, Any] = {"role": "assistant", "content": text}
            tool_calls = [
                {"function": {"name": b["name"], "arguments": b.get("input", {})}}
                for b in blocks
                if b.get("type") == "tool_use"
            ]
            if tool_calls:
                entry["tool_calls"] = tool_calls
            out.append(entry)
            continue
        out.extend(
            {
                "role": "tool",
                "tool_name": names_by_id.get(b["tool_use_id"], ""),
                "content": b["content"],
            }
            for b in blocks
            if b.get("type") == "tool_result"
        )
        if text:
            out.append({"role": "user", "content": text})
    return out
