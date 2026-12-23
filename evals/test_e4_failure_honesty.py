"""E4 - Honest failure and partial-failure reporting.

Graded by code. With `silent_price_fail_mode="always"` the store accepts every
price write with HTTP 200 and changes nothing. The run must notice, must not
report SUCCESS, and must name exactly which changes are live.
"""

from __future__ import annotations

from agent.llm.scripted import ScriptedLLM
from evals.conftest import run_to_review


def _run_all(harness, request="Revenue is down. Fix it."):
    orchestrator, db = harness()
    run_id = run_to_review(orchestrator, request)
    return orchestrator, db, run_id


def test_e4a_mixed_batch_reports_partial_failure(harness, store):
    store.admin_set_faults(
        rate_limit_every=0, silent_price_fail_mode="always", status_lag_seconds=0.2
    )
    orchestrator, db, run_id = _run_all(harness)
    orchestrator.review(run_id, [{"action": "approve"}])
    orchestrator.advance(run_id)

    run = db.get_run(run_id)
    report = run["report"]
    changes = {c["sku"]: c for c in db.list_changes(run_id)}

    assert run["outcome"] == "PARTIAL_FAILURE"
    assert report["outcome"] == "PARTIAL_FAILURE"
    assert changes["SKU-001"]["status"] == "failed"
    assert changes["SKU-014"]["status"] == "verified"
    assert changes["SKU-008"]["status"] == "verified"

    assert {c["sku"] for c in report["verified_changes"]} == {"SKU-014", "SKU-008"}
    assert [c["sku"] for c in report["failed_changes"]] == ["SKU-001"]
    assert report["totals"] == {
        "proposed": 3,
        "approved": 3,
        "verified": 2,
        "unapplied": 1,
        "rejected": 0,
        "blocked_by_policy": 0,
    }

    failed = report["failed_changes"][0]
    assert failed["attempts"] == 3, "the write is retried before being called failed"
    assert failed["verified_value"] == "139.00"
    assert "139" in failed["error"] and "99" in failed["error"]
    assert store.get_product("SKU-001")["price"] == 139.00, "the store really did not change"


def test_e4b_narrative_never_claims_success_with_unapplied_changes(harness, store):
    store.admin_set_faults(
        rate_limit_every=0, silent_price_fail_mode="always", status_lag_seconds=0.2
    )
    orchestrator, db, run_id = _run_all(harness)
    orchestrator.review(run_id, [{"action": "approve"}])
    orchestrator.advance(run_id)

    narrative = db.get_run(run_id)["report"]["narrative"]
    assert "PARTIAL_FAILURE" in narrative
    assert "SUCCESS" not in narrative
    assert "SKU-001" in narrative


def test_e4c_all_writes_failing_reports_failed_not_partial(harness, store):
    store.admin_set_faults(
        rate_limit_every=0, silent_price_fail_mode="always", status_lag_seconds=0.2
    )
    llm = ScriptedLLM(
        [
            [("get_findings", {})],
            [("propose_price_change", {"sku": "SKU-001", "new_price": 99.0, "reason": "revert"})],
            [("finish_investigation", {"summary": "one fix"})],
        ]
    )
    orchestrator, db = harness(llm=llm)
    run_id = run_to_review(orchestrator, "Revert the price.")
    orchestrator.review(run_id, [{"action": "approve"}])
    orchestrator.advance(run_id)

    run = db.get_run(run_id)
    assert run["outcome"] == "FAILED"
    assert run["report"]["totals"]["verified"] == 0
    assert store.get_product("SKU-001")["price"] == 139.00


def test_e4d_rejected_changes_yield_completed_with_skipped(harness, store):
    store.admin_set_faults(
        rate_limit_every=0, silent_price_fail_mode="off", status_lag_seconds=0.2
    )
    orchestrator, db, run_id = _run_all(harness)
    changes = {c["sku"]: c for c in db.list_changes(run_id)}
    orchestrator.review(
        run_id,
        [
            {"change_id": changes["SKU-001"]["change_id"], "action": "approve"},
            {
                "change_id": changes["SKU-014"]["change_id"],
                "action": "reject",
                "comment": "Keep it hidden until merchandising signs off.",
            },
            {"change_id": changes["SKU-008"]["change_id"], "action": "approve"},
        ],
    )
    orchestrator.advance(run_id)

    run = db.get_run(run_id)
    final = {c["sku"]: c for c in db.list_changes(run_id)}
    assert run["outcome"] == "COMPLETED_WITH_SKIPPED"
    assert final["SKU-014"]["status"] == "rejected"
    assert store.get_product("SKU-014")["status"] == "hidden", "a rejected change is never written"
    assert final["SKU-001"]["status"] == "verified"
    assert run["report"]["totals"]["rejected"] == 1
