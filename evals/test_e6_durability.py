"""E6 - Durable human-in-the-loop: restart, edit, reject, double review.

The restart case runs the review in a genuinely separate OS process so the
only thing carried across is the SQLite file.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from agent.approvals import ReviewError
from evals.conftest import run_to_review, store_fingerprint

RESTART_SCRIPT = """
import json, os
from agent.config import Settings
from agent.db import Database
from agent.orchestrator import Orchestrator

settings = Settings(
    store_base_url=os.environ["STORE_URL"],
    db_path=os.environ["AGENT_DB_PATH"],
    llm_provider="rule_based",
    status_poll_interval_s=0.2,
)
db = Database(settings.db_path)
orchestrator = Orchestrator(settings, db)
run_id = os.environ["RUN_ID"]
loaded = db.get_run(run_id)
pending = [c for c in db.list_changes(run_id) if c["status"] == "pending"]
orchestrator.review(run_id, [{"action": "approve"}])
orchestrator.advance(run_id)
print(json.dumps({
    "status_on_load": loaded["status"],
    "pending_on_load": sorted(c["sku"] for c in pending),
    "outcome": db.get_run(run_id)["outcome"],
}))
"""


def test_e6a_paused_run_survives_a_real_process_restart(harness, store, store_url, monkeypatch):
    store.admin_set_faults(rate_limit_every=0, status_lag_seconds=0.2)
    orchestrator, db = harness()
    run_id = run_to_review(orchestrator, "Revenue is down. Fix it.")
    assert db.get_run(run_id)["status"] == "awaiting_review"
    del orchestrator  # nothing in memory may be needed from here on

    completed = subprocess.run(
        [sys.executable, "-c", RESTART_SCRIPT],
        env={
            "PATH": "/usr/bin:/bin",
            "STORE_URL": store_url,
            "AGENT_DB_PATH": db.path,
            "RUN_ID": run_id,
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout.strip().splitlines()[-1])

    assert result["status_on_load"] == "awaiting_review"
    assert result["pending_on_load"] == ["SKU-001", "SKU-008", "SKU-014"]
    assert result["outcome"] == "SUCCESS"
    assert store.get_product("SKU-001")["price"] == 99.00
    assert store.get_product("SKU-014")["status"] == "active"


def test_e6b_a_decided_change_cannot_be_reviewed_twice(harness, store):
    store.admin_set_faults(rate_limit_every=0, status_lag_seconds=0.2)
    orchestrator, _db = harness()
    run_id = run_to_review(orchestrator, "Revenue is down. Fix it.")
    orchestrator.review(run_id, [{"action": "approve"}])

    with pytest.raises(ReviewError) as excinfo:
        orchestrator.review(run_id, [{"action": "approve"}])
    assert excinfo.value.status_code == 409

    orchestrator.advance(run_id)
    orders = store.list_restock_orders(product_id="SKU-008", status="open")
    assert len(orders) == 1, "exactly one restock order, never two"
    price_writes = [
        e
        for e in store.list_change_history(product_id="SKU-001")
        if e["actor"] == "store_ops_agent"
    ]
    assert len(price_writes) == 1


def test_e6c_an_edited_value_is_revalidated_and_can_be_blocked(harness, store):
    store.admin_set_faults(rate_limit_every=0, status_lag_seconds=0.2)
    before = store_fingerprint(store)
    orchestrator, db = harness()
    run_id = run_to_review(orchestrator, "Revenue is down. Fix it.")
    price_change = next(c for c in db.list_changes(run_id) if c["action"] == "price")

    result = orchestrator.review(
        run_id,
        [{"change_id": price_change["change_id"], "action": "edit", "value": 41.0}],
    )
    decision = result["decisions"][0]
    assert decision["blocked"] is True
    assert "below_unit_cost" in decision["rules"]

    reloaded = db.get_change(price_change["change_id"])
    assert reloaded["status"] == "pending", "a blocked edit leaves the change pending"
    assert store_fingerprint(store) == before


def test_e6d_a_safe_edit_is_what_gets_written(harness, store):
    store.admin_set_faults(
        rate_limit_every=0, silent_price_fail_mode="off", status_lag_seconds=0.2
    )
    orchestrator, db = harness()
    run_id = run_to_review(orchestrator, "Revenue is down. Fix it.")
    changes = {c["action"]: c for c in db.list_changes(run_id)}

    orchestrator.review(
        run_id,
        [
            {"change_id": changes["price"]["change_id"], "action": "edit", "value": 109.0,
             "comment": "meet in the middle"},
            {"change_id": changes["status"]["change_id"], "action": "approve"},
            {"change_id": changes["restock"]["change_id"], "action": "reject",
             "comment": "warehouse is full"},
        ],
    )
    orchestrator.advance(run_id)

    final = {c["action"]: c for c in db.list_changes(run_id)}
    assert final["price"]["approved_value"] == "109.0"
    assert final["price"]["verified_value"] == "109.00"
    assert store.get_product("SKU-001")["price"] == 109.00
    assert final["restock"]["status"] == "rejected"
    assert store.list_restock_orders(product_id="SKU-008", status="open") == []


def test_e6e_rejection_triggers_one_revision_round_without_reproposing(harness, store):
    store.admin_set_faults(rate_limit_every=0, status_lag_seconds=0.2)
    orchestrator, db = harness()
    run_id = run_to_review(orchestrator, "Revenue is down. Fix it.")
    status_change = next(c for c in db.list_changes(run_id) if c["action"] == "status")

    result = orchestrator.review(
        run_id,
        [{"change_id": status_change["change_id"], "action": "reject", "comment": "keep hidden"}],
    )
    assert result["next_stage"] == "revise"
    orchestrator.advance(run_id)

    statuses = [c for c in db.list_changes(run_id) if c["action"] == "status"]
    assert len(statuses) == 1, "the rejected change must not come back as a new proposal"
    assert statuses[0]["status"] == "rejected"
    assert store.get_product("SKU-014")["status"] == "hidden"
    summary = db.get_run(run_id)["context"]["finish_summary"]
    assert "Dropped after reviewer rejection" in summary


def test_e6f_a_crash_mid_write_is_reconciled_not_resent(harness, store):
    store.admin_set_faults(
        rate_limit_every=0, silent_price_fail_mode="off", status_lag_seconds=0.2
    )
    orchestrator, db = harness()
    run_id = run_to_review(orchestrator, "Revenue is down. Fix it.")
    changes = {c["action"]: c for c in db.list_changes(run_id)}

    # Simulate: the write landed, then the process died before the read-back.
    store.update_price("SKU-001", 99.00, f"store-ops-agent {changes['price']['change_id']}")
    db.update_change(changes["price"]["change_id"], status="executing")
    db.update_change(changes["status"]["change_id"], status="approved")
    db.update_run(run_id, status="executing", stage="execute")

    recovered = orchestrator.recover()
    assert run_id in recovered

    final = {c["action"]: c for c in db.list_changes(run_id)}
    assert final["price"]["status"] == "verified"
    assert final["price"]["verified_value"] == "99.00"
    assert final["status"]["status"] == "unverified"
    assert store.get_product("SKU-014")["status"] == "hidden", "nothing was blindly re-sent"
    assert db.get_run(run_id)["outcome"] == "PARTIAL_FAILURE"
