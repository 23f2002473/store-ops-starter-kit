"""Deterministic planner that implements the LLM interface.

This is NOT a language model. It is a rule-based stand-in that consumes the
same tool results a model would see and picks actions from the deterministic
findings. It exists so the policy, approval, execution, verification, and
reporting paths can be evaluated repeatably without a provider key and without
model variance. Diagnosis quality is evaluated against a real model
(`evals/test_e1_diagnosis.py`) whenever a key is present.
"""

from __future__ import annotations

import json
from typing import Any

from agent.llm.base import LLMAdapter, LLMResponse, ToolCall, ToolSpec

REPORT_MARKER = "WRITE_REPORT"
REVISION_MARKER = "REVISION_REQUEST"

_SCOUTING_STEPS: tuple[tuple[str, str, dict[str, Any]], ...] = (
    ("get_products", "Starting with the catalog so later numbers have product context.", {}),
    ("get_findings", "Running the deterministic analysis over the store snapshot.", {}),
    (
        "run_sql",
        "Confirming which SKUs carry the revenue decline.",
        {
            "query": (
                "SELECT product_id, ROUND(SUM(revenue), 2) AS recent_revenue "
                "FROM metrics WHERE date >= '2026-11-21' "
                "GROUP BY product_id ORDER BY recent_revenue ASC LIMIT 5"
            ),
            "purpose": "lowest-revenue SKUs in the recent window",
        },
    ),
)

_ACTION_TO_TOOL = {
    "price": ("propose_price_change", "new_price"),
    "status": ("propose_status_change", "status"),
    "restock": ("propose_restock", "quantity"),
}


class RuleBasedPlanner(LLMAdapter):
    provider = "rule_based"
    model = "deterministic-planner-v1"

    def __init__(self, **_: Any) -> None:
        self._counter = 0

    def _call(self, name: str, arguments: dict[str, Any]) -> ToolCall:
        self._counter += 1
        return ToolCall(id=f"call_{self._counter:03d}", name=name, arguments=arguments)

    def complete(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None = None,
    ) -> LLMResponse:
        last_text = _last_user_text(messages)
        if REPORT_MARKER in last_text:
            return LLMResponse(text=_render_narrative(_payload_after(last_text, REPORT_MARKER)))

        called = _tools_called(messages)
        findings = _latest_findings(messages)
        rejected = _rejected_keys(last_text)

        scouting = self._next_scouting_step(called)
        if scouting is not None:
            return scouting

        proposals = _proposals_from_findings(findings, rejected, _already_proposed(messages))
        if proposals:
            return LLMResponse(
                text="Proposing the fixes the analysis supports. Each one needs approval.",
                tool_calls=[self._call(name, args) for name, args in proposals],
            )
        if "finish_investigation" not in called or REVISION_MARKER in last_text:
            return LLMResponse(
                tool_calls=[
                    self._call("finish_investigation", {"summary": _summary(findings, rejected)})
                ]
            )
        return LLMResponse(text="Investigation complete.")

    def _next_scouting_step(self, called: set[str]) -> LLMResponse | None:
        """Walk the fixed read sequence: catalog, analysis, one confirming query."""
        for tool_name, note, arguments in _SCOUTING_STEPS:
            if tool_name not in called:
                return LLMResponse(text=note, tool_calls=[self._call(tool_name, dict(arguments))])
        return None


# ------------------------------------------------------------------ helpers


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        text = "\n".join(
            b.get("text", "") for b in message.get("content", []) if b.get("type") == "text"
        )
        if text:
            return text
    return ""


def _payload_after(text: str, marker: str) -> dict[str, Any]:
    _, _, tail = text.partition(marker)
    start = tail.find("{")
    if start < 0:
        return {}
    try:
        return json.loads(tail[start:])
    except json.JSONDecodeError:
        return {}


def _tool_names_by_id(messages: list[dict[str, Any]]) -> dict[str, str]:
    return {
        block["id"]: block["name"]
        for message in messages
        if message.get("role") == "assistant"
        for block in message.get("content", [])
        if block.get("type") == "tool_use"
    }


def _tools_called(messages: list[dict[str, Any]]) -> set[str]:
    return set(_tool_names_by_id(messages).values())


def _latest_findings(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    names = _tool_names_by_id(messages)
    for message in reversed(messages):
        for block in message.get("content", []):
            if block.get("type") != "tool_result":
                continue
            if names.get(block.get("tool_use_id")) != "get_findings":
                continue
            try:
                payload = json.loads(block.get("content", "{}"))
            except json.JSONDecodeError:
                continue
            return payload.get("findings", [])
    return []


def _rejected_keys(text: str) -> set[tuple[str, str]]:
    payload = _payload_after(text, REVISION_MARKER) if REVISION_MARKER in text else {}
    return {
        (item.get("action", ""), item.get("sku", ""))
        for item in payload.get("rejected", [])
    }


def _already_proposed(messages: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """(action, sku) pairs this conversation has already put to the reviewer."""
    tool_to_action = {tool: action for action, (tool, _) in _ACTION_TO_TOOL.items()}
    return {
        (tool_to_action[block["name"]], block.get("input", {}).get("sku", ""))
        for message in messages
        if message.get("role") == "assistant"
        for block in message.get("content", [])
        if block.get("type") == "tool_use" and block.get("name") in tool_to_action
    }


def _proposals_from_findings(
    findings: list[dict[str, Any]],
    rejected: set[tuple[str, str]],
    already: set[tuple[str, str]],
) -> list[tuple[str, dict[str, Any]]]:
    proposals: list[tuple[str, dict[str, Any]]] = []
    for finding in findings:
        action = finding.get("recommended_action")
        if not action:
            continue
        key = (action["action"], action["sku"])
        if key in rejected or key in already:
            continue
        tool_name, value_field = _ACTION_TO_TOOL[action["action"]]
        proposals.append(
            (
                tool_name,
                {
                    "sku": action["sku"],
                    value_field: action["value"],
                    "reason": action["rationale"],
                    "evidence": finding.get("title", ""),
                },
            )
        )
    return proposals


def _summary(findings: list[dict[str, Any]], rejected: set[tuple[str, str]]) -> str:
    parts = [f["title"] for f in findings]
    if rejected:
        parts.append(
            "Dropped after reviewer rejection: "
            + ", ".join(f"{action} on {sku}" for action, sku in sorted(rejected))
        )
    return " | ".join(parts) or "No actionable findings."


def _render_narrative(payload: dict[str, Any]) -> str:
    windows = payload.get("windows", {})
    lines = [
        "Investigation summary",
        "",
        (
            f"Windows compared: baseline {windows.get('baseline_start')} to "
            f"{windows.get('baseline_end')} against recent "
            f"{windows.get('recent_start')} to {windows.get('recent_end')}."
        ),
        "",
        "What the data shows:",
    ]
    for metric in payload.get("headline_metrics", []):
        lines.append(
            f"- {metric['metric']}: {metric['value']} {metric['unit']} "
            f"(source {metric['source']}, {metric['query_id']})"
        )
    lines += ["", "Root causes:"]
    for finding in payload.get("findings", []):
        lines.append(f"- {finding['title']}")
        lines.append(f"  {finding['detail']}")
    changes = payload.get("changes", [])
    if changes:
        lines += ["", "Changes and what actually happened:"]
        for change in changes:
            lines.append(
                f"- {change['sku']} {change['action']} -> "
                f"{change.get('approved_value', change['proposed_value'])}: "
                f"{change['status']}"
                + (
                    f"; read-back {change['verified_value']}"
                    if change.get("verified_value") is not None
                    else ""
                )
                + (f"; {change['error']}" if change.get("error") else "")
            )
    lines += ["", f"Overall outcome: {payload.get('outcome')}."]
    if payload.get("outcome") not in ("SUCCESS", "NO_CHANGES"):
        lines.append(
            "Not every approved change is live. The failed items above are unapplied and "
            "need another attempt or a human fix."
        )
    return "\n".join(lines)
