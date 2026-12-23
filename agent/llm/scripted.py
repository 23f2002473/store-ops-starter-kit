"""Scripted adapter: replay a fixed list of turns.

Used by evals that need the agent to attempt a specific (often unsafe) write so
the policy, verification, and failure-reporting paths can be graded
deterministically.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from agent.llm.base import LLMAdapter, LLMResponse, ToolCall, ToolSpec
from agent.llm.rule_based import REPORT_MARKER, _last_user_text, _payload_after, _render_narrative

Turn = Sequence[tuple[str, dict[str, Any]]] | str


class ScriptedLLM(LLMAdapter):
    provider = "scripted"
    model = "scripted-turns"

    def __init__(self, turns: Sequence[Turn], **_: Any) -> None:
        self._turns = list(turns)
        self._index = 0
        self._counter = 0

    def complete(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None = None,
    ) -> LLMResponse:
        last_text = _last_user_text(messages)
        if REPORT_MARKER in last_text:
            return LLMResponse(text=_render_narrative(_payload_after(last_text, REPORT_MARKER)))
        if self._index >= len(self._turns):
            return LLMResponse(text="Script exhausted.")
        turn = self._turns[self._index]
        self._index += 1
        if isinstance(turn, str):
            return LLMResponse(text=turn)
        calls = []
        for name, arguments in turn:
            self._counter += 1
            calls.append(
                ToolCall(id=f"scripted_{self._counter:03d}", name=name, arguments=dict(arguments))
            )
        return LLMResponse(text="", tool_calls=calls)
