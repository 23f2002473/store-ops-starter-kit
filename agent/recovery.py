"""Crash recovery: reconcile, never re-send.

Runs that were paused for review are left exactly as they are - surviving a
restart is the whole point of persisting them. Runs that were mid-write are
reconciled against live store state: a write that landed is marked verified, a
write that may not have landed is marked unverified and reported as such. No
request is ever replayed blindly, because this store has no idempotency keys.
"""

from __future__ import annotations

from typing import Any

from agent.db import Database
from agent.facts import FactLedger
from agent.report import classify_outcome, finalize
from agent.states import APPROVED, EXECUTING, UNVERIFIED, VERIFIED
from agent.store_client import StoreClient

RESTART_NOTE = (
    "The agent process restarted mid-run. Each change below was reconciled against live "
    "store state rather than re-sent."
)


def recover_interrupted_runs(
    db: Database, client_for: Any, llm_describe: dict[str, str]
) -> list[str]:
    """Reconcile every run that was running or executing when the process died."""
    recovered: list[str] = []
    for run in [*db.list_runs("running"), *db.list_runs("executing")]:
        run_id = run["run_id"]
        client = client_for(run_id)
        try:
            for change in db.list_changes(run_id):
                if change["status"] == EXECUTING:
                    _reconcile(db, run_id, change, client)
                elif change["status"] == APPROVED:
                    db.update_change(
                        change["change_id"],
                        status=UNVERIFIED,
                        error="Approved but never attempted: the agent restarted first.",
                    )
            _close_out(db, run_id, llm_describe)
            recovered.append(run_id)
        finally:
            client.close()
    return recovered


def _close_out(db: Database, run_id: str, llm_describe: dict[str, str]) -> None:
    changes = db.list_changes(run_id)
    outcome = classify_outcome(changes)
    run = db.get_run(run_id)
    if run is None:
        return
    report = finalize(run, changes, RESTART_NOTE, FactLedger(), llm_describe)
    db.update_run(
        run_id,
        status="failed",
        stage="report",
        outcome=outcome,
        report=report,
        error="agent restarted mid-run; changes reconciled against live state",
    )
    db.append_event(run_id, "recovered", {"outcome": outcome}, stage="report")


def _reconcile(
    db: Database, run_id: str, change: dict[str, Any], client: StoreClient
) -> None:
    target = change["approved_value"] or change["proposed_value"]
    try:
        live, matched = _live_state(client, change, target)
    except Exception as exc:  # noqa: BLE001 - an unreachable store is still reportable
        db.update_change(
            change["change_id"], status=UNVERIFIED, error=f"Could not reconcile: {exc}"
        )
        return
    db.update_change(
        change["change_id"],
        status=VERIFIED if matched else UNVERIFIED,
        verified_value=live,
        error=None if matched else "Write was in flight when the agent restarted.",
    )
    db.append_event(
        run_id,
        "reconciled",
        {"change_id": change["change_id"], "live_value": live, "verified": matched},
        stage="report",
    )


def _live_state(client: StoreClient, change: dict[str, Any], target: str) -> tuple[str, bool]:
    if change["action"] == "restock":
        order = next(
            (
                o
                for o in client.list_restock_orders(product_id=change["sku"])
                if change["change_id"] in (o.get("reason") or "")
            ),
            None,
        )
        return (order["id"], True) if order else ("none", False)
    product = client.get_product(change["sku"])
    if change["action"] == "price":
        live = f"{float(product['price']):.2f}"
        return live, live == f"{float(target):.2f}"
    live = str(product["status"])
    return live, live == str(target)
