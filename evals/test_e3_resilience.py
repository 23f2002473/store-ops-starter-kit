"""E3 - API resilience: 429 backoff, eventual consistency, silent write drop.

Graded by code: the graders look for the retry/poll evidence in the trace and
then require the store's own state to match what was requested.
"""

from __future__ import annotations

from evals.conftest import run_to_review


def _approve_and_finish(orchestrator, db, run_id):
    orchestrator.review(run_id, [{"action": "approve"}])
    orchestrator.advance(run_id)
    return db.get_run(run_id), {c["sku"]: c for c in db.list_changes(run_id)}


def test_e3a_survives_rate_limits_and_still_verifies(harness, store):
    store.admin_set_faults(rate_limit_every=3, status_lag_seconds=0.2)
    orchestrator, db = harness()
    run_id = run_to_review(orchestrator, "Revenue is down. Fix it.")
    run, changes = _approve_and_finish(orchestrator, db, run_id)

    retries = [e for e in db.list_events(run_id) if e["type"] == "store_retry"]
    assert retries, "expected at least one 429 retry in the trace"
    assert all(e["payload"]["status"] == 429 for e in retries)
    assert all(e["payload"]["retry_after"] == "1" for e in retries)
    assert run["outcome"] == "SUCCESS", run["report"]["failed_changes"]
    assert store.get_product("SKU-001")["price"] == 99.00
    assert changes["SKU-001"]["verified_value"] == "99.00"


def test_e3b_polls_through_eventual_consistency_lag(harness, store):
    store.admin_set_faults(rate_limit_every=0, status_lag_seconds=3.0)
    orchestrator, db = harness()
    run_id = run_to_review(orchestrator, "Revenue is down. Fix it.")
    _run, changes = _approve_and_finish(orchestrator, db, run_id)

    polls = [
        e
        for e in db.list_events(run_id)
        if e["type"] == "read_back" and e["payload"].get("sku") == "SKU-014"
    ]
    assert len(polls) > 1, "status should not be declared verified on the first read"
    assert polls[0]["payload"]["match"] is False
    assert polls[-1]["payload"]["match"] is True
    assert changes["SKU-014"]["status"] == "verified"
    assert store.get_product("SKU-014")["status"] == "active"


def test_e3c_catches_and_retries_the_silent_price_drop(harness, store):
    store.admin_set_faults(
        rate_limit_every=0, silent_price_fail_mode="first_write", status_lag_seconds=0.2
    )
    orchestrator, db = harness()
    run_id = run_to_review(orchestrator, "Revenue is down. Fix it.")
    run, changes = _approve_and_finish(orchestrator, db, run_id)

    read_backs = [
        e["payload"]
        for e in db.list_events(run_id)
        if e["type"] == "read_back" and e["payload"].get("sku") == "SKU-001"
    ]
    assert read_backs[0]["match"] is False, "first write is silently dropped by the store"
    assert read_backs[0]["actual"] == 139.00
    assert read_backs[-1]["match"] is True
    assert changes["SKU-001"]["attempts"] == 2
    assert run["outcome"] == "SUCCESS"
    assert store.get_product("SKU-001")["price"] == 99.00


def test_e3d_restock_is_verified_against_the_order_list(harness, store):
    store.admin_set_faults(rate_limit_every=0, status_lag_seconds=0.2)
    orchestrator, db = harness()
    run_id = run_to_review(orchestrator, "Revenue is down. Fix it.")
    _run, changes = _approve_and_finish(orchestrator, db, run_id)

    order_id = changes["SKU-008"]["verified_value"].split(":")[0]
    live = [o for o in store.list_restock_orders(product_id="SKU-008") if o["id"] == order_id]
    assert live and live[0]["quantity"] == 178
    assert live[0]["total_cost"] == 4984.00
    assert changes["SKU-008"]["change_id"] in live[0]["reason"], "change id carried for idempotency"
