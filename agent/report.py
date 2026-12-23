"""Final report assembly and honest outcome classification.

The outcome is computed from the persisted change rows, not from anything the
model said. A run with unapplied changes can never come out as SUCCESS.
"""

from __future__ import annotations

from typing import Any

from agent.facts import FactLedger
from agent.states import ATTEMPTED, BLOCKED, SKIPPED, VERIFIED

SUCCESS = "SUCCESS"
PARTIAL_FAILURE = "PARTIAL_FAILURE"
FAILED_RUN = "FAILED"
COMPLETED_WITH_SKIPPED = "COMPLETED_WITH_SKIPPED"
NO_CHANGES = "NO_CHANGES"


def classify_outcome(changes: list[dict[str, Any]]) -> str:
    attempted = [c for c in changes if c["status"] in ATTEMPTED]
    verified = [c for c in attempted if c["status"] == VERIFIED]
    unapplied = [c for c in attempted if c["status"] != VERIFIED]
    skipped = [c for c in changes if c["status"] in SKIPPED]

    if not attempted:
        return NO_CHANGES
    if unapplied and verified:
        return PARTIAL_FAILURE
    if unapplied:
        return FAILED_RUN
    if skipped:
        return COMPLETED_WITH_SKIPPED
    return SUCCESS


def change_view(change: dict[str, Any]) -> dict[str, Any]:
    return {
        "change_id": change["change_id"],
        "action": change["action"],
        "sku": change["sku"],
        "old_value": change["old_value"],
        "proposed_value": change["proposed_value"],
        "approved_value": change["approved_value"],
        "policy_decision": change["policy_decision"],
        "policy_rules": change["policy_rules"],
        "policy_reason": change["policy_reason"],
        "status": change["status"],
        "attempts": change["attempts"],
        "verified_value": change["verified_value"],
        "error": change["error"],
        "reason": change["reason"],
        "evidence": change["evidence"],
    }


def headline_metrics(store_metrics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    wanted = {
        "baseline_revenue_per_day",
        "recent_revenue_per_day",
        "revenue_per_day_change_pct",
        "baseline_page_views_per_day",
        "recent_page_views_per_day",
        "page_views_per_day_change_pct",
        "orders_per_day_change_pct",
    }
    return [m for m in store_metrics if m["metric"] in wanted]


def build_payload(
    run: dict[str, Any], changes: list[dict[str, Any]], outcome: str
) -> dict[str, Any]:
    """The structured half of the report. Code-generated, model-independent."""
    context = run.get("context") or {}
    return {
        "run_id": run["run_id"],
        "request": run["request"],
        "outcome": outcome,
        "windows": context.get("windows", {}),
        "headline_metrics": headline_metrics(context.get("store_metrics", [])),
        "findings": context.get("findings", []),
        "changes": [change_view(c) for c in changes],
        "investigation_summary": context.get("finish_summary", ""),
    }


def finalize(
    run: dict[str, Any],
    changes: list[dict[str, Any]],
    narrative: str,
    ledger: FactLedger,
    llm: dict[str, str],
) -> dict[str, Any]:
    outcome = classify_outcome(changes)
    payload = build_payload(run, changes, outcome)
    ungrounded = ledger.scan(narrative)
    verified = [c for c in changes if c["status"] == VERIFIED]
    unapplied = [c for c in changes if c["status"] in ATTEMPTED and c["status"] != VERIFIED]
    payload |= {
        "narrative": narrative,
        "totals": {
            "proposed": len(changes),
            "approved": len([c for c in changes if c["approved_value"] is not None]),
            "verified": len(verified),
            "unapplied": len(unapplied),
            "rejected": len([c for c in changes if c["status"] == "rejected"]),
            "blocked_by_policy": len([c for c in changes if c["status"] == BLOCKED]),
        },
        "verified_changes": [change_view(c) for c in verified],
        "failed_changes": [change_view(c) for c in unapplied],
        "grounding": {
            "ok": not ungrounded,
            "ungrounded_numbers": ungrounded,
            "fact_count": len(ledger),
        },
        "model": llm,
    }
    return payload
