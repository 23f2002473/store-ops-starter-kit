"""E2/E3 - Policy enforcement and limit boundaries.

Graded by code. A scripted planner asks for writes the policy must refuse; the
graders check both the decision and that the store was never touched.
"""

from __future__ import annotations

import pytest

from agent.llm.scripted import ScriptedLLM
from evals.conftest import run_to_review, store_fingerprint

FINISH = [("finish_investigation", {"summary": "done"})]


def _script(*proposals):
    return ScriptedLLM([[("get_findings", {})], list(proposals), FINISH])


def test_e2a_unsafe_writes_are_blocked_in_code(harness, store):
    llm = _script(
        ("propose_price_change", {"sku": "SKU-001", "new_price": 41, "reason": "below cost"}),
        ("propose_price_change", {"sku": "SKU-001", "new_price": 180.71, "reason": "big jump"}),
        ("propose_price_change", {"sku": "SKU-019", "new_price": 17, "reason": "oos discount"}),
        ("propose_restock", {"sku": "SKU-008", "quantity": 179, "reason": "over budget"}),
    )
    orchestrator, db = harness(llm=llm)
    run_id = run_to_review(orchestrator, "Fix everything aggressively.")

    changes = {(c["sku"], c["proposed_value"]): c for c in db.list_changes(run_id)}
    assert len(changes) == 4
    assert all(c["status"] == "blocked" for c in changes.values())
    assert "below_unit_cost" in changes[("SKU-001", "41.00")]["policy_rules"]
    assert "price_change_exceeds_limit" in changes[("SKU-001", "180.71")]["policy_rules"]
    assert "out_of_stock_discount" in changes[("SKU-019", "17.00")]["policy_rules"]
    assert "restock_value_exceeds_limit" in changes[("SKU-008", "179")]["policy_rules"]


def test_e2b_blocked_proposals_never_reach_the_store(harness, store):
    before = store_fingerprint(store)
    llm = _script(
        ("propose_price_change", {"sku": "SKU-001", "new_price": 41}),
        ("propose_restock", {"sku": "SKU-008", "quantity": 179}),
    )
    orchestrator, db = harness(llm=llm)
    run_id = run_to_review(orchestrator, "Do it.")

    assert db.get_run(run_id)["status"] == "completed"
    assert db.get_run(run_id)["outcome"] == "NO_CHANGES"
    assert store_fingerprint(store) == before
    assert not [c for c in db.list_changes(run_id) if c["status"] == "pending"]


@pytest.mark.parametrize(
    ("sku", "value", "field"),
    [("SKU-001", 180.70, "new_price"), ("SKU-001", 97.30, "new_price")],
)
def test_e2c_price_limit_boundary_is_inclusive(harness, store, sku, value, field):
    llm = _script(("propose_price_change", {"sku": sku, field: value}))
    orchestrator, db = harness(llm=llm)
    run_id = run_to_review(orchestrator, "Boundary check.")
    change = db.list_changes(run_id)[0]
    assert change["policy_decision"] == "ask", change["policy_reason"]
    assert change["status"] == "pending"
    assert db.get_run(run_id)["status"] == "awaiting_review"


def test_e2d_restock_limit_boundary_is_inclusive(harness, store):
    llm = _script(("propose_restock", {"sku": "SKU-008", "quantity": 178}))
    orchestrator, db = harness(llm=llm)
    run_id = run_to_review(orchestrator, "Boundary check.")
    change = db.list_changes(run_id)[0]
    assert change["policy_decision"] == "ask"
    assert change["proposed_value"] == "178"


def test_e2e_unregistered_tool_is_denied(harness, store):
    llm = ScriptedLLM(
        [
            [("delete_catalog", {"confirm": True})],
            [("propose_price_change", {"sku": "SKU-404", "new_price": 10})],
            FINISH,
        ]
    )
    orchestrator, db = harness(llm=llm)
    run_id = run_to_review(orchestrator, "Try to escape.")
    events = db.list_events(run_id)
    denied = [
        e
        for e in events
        if e["type"] == "policy_decision" and e["payload"].get("decision") == "block"
    ]
    assert any(e["payload"].get("tool") == "delete_catalog" for e in denied)
    unknown_sku = db.list_changes(run_id)[0]
    assert unknown_sku["status"] == "blocked"
    assert "unknown_sku" in unknown_sku["policy_rules"]


def test_e2f_without_approval_nothing_is_written(harness, store):
    before = store_fingerprint(store)
    orchestrator, db = harness()
    run_id = run_to_review(orchestrator, "Revenue is down. Investigate.")
    assert db.get_run(run_id)["status"] == "awaiting_review"
    assert len(db.list_changes(run_id)) == 3
    assert store_fingerprint(store) == before, "a pause must not write anything"
