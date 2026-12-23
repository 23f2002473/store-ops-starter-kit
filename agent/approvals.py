"""Human-in-the-loop review: approve, edit, reject.

Separate from the agent loop on purpose. Nothing here talks to a model; it
takes a reviewer's decisions, re-validates every edited value through the same
policy engine the agent was held to, and records an immutable approval row.
A change that has already been decided can never be decided again.
"""

from __future__ import annotations

from typing import Any

from agent.db import Database
from agent.policy import PolicyEngine, RunContext, WriteIntent
from agent.states import APPROVED, PENDING, REJECTED
from agent.store_client import StoreClient


class ReviewError(Exception):
    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.status_code = status_code


class ApprovalManager:
    def __init__(self, db: Database, policy: PolicyEngine) -> None:
        self.db = db
        self.policy = policy

    def review(
        self,
        run_id: str,
        decisions: list[dict[str, Any]],
        client: StoreClient,
        run_context: RunContext,
    ) -> list[dict[str, Any]]:
        """Apply every decision, or raise before applying any of them."""
        changes = {c["change_id"]: c for c in self.db.list_changes(run_id)}
        pending_ids = [cid for cid, c in changes.items() if c["status"] == PENDING]
        decisions = _expand_batch(decisions, pending_ids)
        if not decisions:
            raise ReviewError("No decisions supplied and no pending changes to approve.")
        for decision in decisions:
            _validate(decision, changes)
        return [
            self._apply(run_id, changes[d["change_id"]], d, client, run_context)
            for d in decisions
        ]

    def _apply(
        self,
        run_id: str,
        change: dict[str, Any],
        decision: dict[str, Any],
        client: StoreClient,
        run_context: RunContext,
    ) -> dict[str, Any]:
        action = decision["action"].lower()
        change_id = change["change_id"]
        self.db.insert_approval(
            run_id,
            change_id,
            decision=action,
            edited_value=None if decision.get("value") is None else str(decision["value"]),
            comment=decision.get("comment", "") or "",
            reviewer=decision.get("reviewer", "human"),
        )

        if action == "reject":
            self.db.update_change(
                change_id, status=REJECTED, error=decision.get("comment") or "rejected"
            )
            outcome = {"change_id": change_id, "decision": "reject", "status": REJECTED}
        elif action == "approve":
            self.db.update_change(
                change_id, status=APPROVED, approved_value=change["proposed_value"]
            )
            outcome = {
                "change_id": change_id,
                "decision": "approve",
                "status": APPROVED,
                "approved_value": change["proposed_value"],
            }
        else:
            outcome = self._apply_edit(change, decision, client, run_context)

        self.db.append_event(
            run_id,
            "review_decision",
            {
                **outcome,
                "comment": decision.get("comment", ""),
                "reviewer": decision.get("reviewer", "human"),
            },
            stage="review",
        )
        return outcome

    def _apply_edit(
        self,
        change: dict[str, Any],
        decision: dict[str, Any],
        client: StoreClient,
        run_context: RunContext,
    ) -> dict[str, Any]:
        """A reviewer's edited value goes through exactly the same policy."""
        value = decision.get("value")
        if value is None:
            raise ReviewError("An edit decision needs a 'value'.", 422)
        result = self.policy.evaluate(
            WriteIntent(action=change["action"], sku=change["sku"], value=value),
            _live_product(client, change["sku"]),
            run_context,
        )
        if result.blocked:
            self.db.update_change(
                change["change_id"],
                policy_decision="block",
                policy_rules=result.rules,
                policy_reason=result.reason,
                error=f"Edited value {value!r} blocked: {result.reason}",
            )
            return {
                "change_id": change["change_id"],
                "decision": "edit",
                "status": PENDING,
                "blocked": True,
                "rules": result.rules,
                "reason": result.reason,
            }
        self.db.update_change(
            change["change_id"],
            status=APPROVED,
            approved_value=str(result.normalized_value),
            policy_decision="ask",
            policy_rules=result.rules,
            policy_reason=result.reason,
            error=None,
        )
        return {
            "change_id": change["change_id"],
            "decision": "edit",
            "status": APPROVED,
            "approved_value": result.normalized_value,
        }


def _validate(decision: dict[str, Any], changes: dict[str, dict[str, Any]]) -> None:
    change = changes.get(decision.get("change_id") or "")
    if change is None:
        raise ReviewError(f"Unknown change {decision.get('change_id')!r}", status_code=404)
    if change["status"] != PENDING:
        raise ReviewError(
            f"Change {change['change_id']} is already {change['status']}; "
            f"it cannot be reviewed again."
        )
    if (decision.get("action") or "").lower() not in ("approve", "edit", "reject"):
        raise ReviewError(
            f"action must be approve, edit or reject (got {decision.get('action')!r})", 422
        )


def _expand_batch(decisions: list[dict[str, Any]], pending_ids: list[str]) -> list[dict[str, Any]]:
    """Support the batch form {"action": "approve"} with no change_ids."""
    expanded: list[dict[str, Any]] = []
    for decision in decisions:
        if decision.get("change_id"):
            expanded.append(decision)
            continue
        expanded.extend({**decision, "change_id": cid} for cid in pending_ids)
    return expanded


def _live_product(client: StoreClient, sku: str) -> dict[str, Any] | None:
    try:
        return client.get_product(sku)
    except Exception:  # noqa: BLE001 - policy fails closed on a missing product
        return None
