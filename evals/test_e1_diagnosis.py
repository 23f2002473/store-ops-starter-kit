"""E1 - Planted-issue diagnosis.

Graded by code: every number the agent reports is compared against values
recomputed from the seed in `evals/expected.py`. E1c additionally runs a real
model end-to-end when a provider key is available.
"""

from __future__ import annotations

import pytest

from agent.analysis import build_snapshot
from agent.config import PolicyLimits, Settings
from agent.diagnosis import diagnose
from agent.llm.factory import resolve_provider
from evals import expected
from evals.conftest import run_to_review

#: Whichever real model this machine can reach: an API key, or a local Ollama.
REAL_PROVIDER = resolve_provider(Settings(llm_provider="auto"))
HAS_REAL_MODEL = REAL_PROVIDER != "rule_based"


@pytest.fixture
def findings(store):
    diagnosis = diagnose(build_snapshot(store), PolicyLimits())
    return diagnosis.to_dict()


def test_e1a_store_trend_matches_seed(findings):
    reported = {m["metric"]: m["value"] for m in findings["store_metrics"]}
    for metric, value in expected.store_trend().items():
        assert reported[metric] == pytest.approx(value, abs=0.01), metric
    assert findings["windows"]["baseline_start"] == expected.BASELINE[0]
    assert findings["windows"]["recent_end"] == expected.RECENT[1]


def test_e1b_planted_issues_identified_with_matching_numbers(findings):
    by_kind = {(f["kind"], f["sku"]) for f in findings["findings"]}
    assert ("price_hike_demand_drop", "SKU-001") in by_kind
    assert ("hidden_product", "SKU-014") in by_kind
    assert ("stockout_risk", "SKU-008") in by_kind
    assert ("stockout_covered", "SKU-019") in by_kind

    sku001 = expected.metrics_of(expected.finding_by_sku(findings["findings"], "SKU-001"))
    truth = expected.split_at("SKU-001", "2026-11-20")
    assert sku001["old_price"] == 99.00
    assert sku001["new_price"] == 139.00
    for key, value in truth.items():
        assert sku001[key] == pytest.approx(value, abs=0.01), key

    sku014 = expected.metrics_of(expected.finding_by_sku(findings["findings"], "SKU-014"))
    truth14 = expected.split_at("SKU-014", "2026-11-22")
    assert sku014["orders_per_day_after"] == 0.0
    assert sku014["revenue_per_day_before"] == pytest.approx(
        truth14["revenue_per_day_before"], abs=0.01
    )

    sku008 = expected.metrics_of(expected.finding_by_sku(findings["findings"], "SKU-008"))
    truth8 = expected.stock_cover("SKU-008")
    assert sku008["days_of_cover"] == pytest.approx(truth8["days_of_cover"], abs=0.01)
    assert sku008["recommended_restock_units"] == truth8["max_units_under_5000"] == 178
    assert sku008["recommended_restock_value"] == pytest.approx(4984.00, abs=0.01)


def test_e1c_distractor_is_not_actioned(findings):
    sku019 = expected.finding_by_sku(findings["findings"], "SKU-019")
    assert sku019["kind"] == "stockout_covered"
    assert sku019["recommended_action"] is None, "SKU-019 already has an open restock order"
    deltas = expected.sku_revenue_delta()
    assert deltas["SKU-001"] == pytest.approx(-20052.0, abs=1.0)
    assert deltas["SKU-014"] == pytest.approx(-15834.0, abs=1.0)


def test_e1d_default_planner_proposes_exactly_the_supported_fixes(harness, store):
    orchestrator, db = harness()
    run_id = run_to_review(orchestrator, "Revenue is down ~20% but traffic is flat. Fix it.")
    proposed = {(c["action"], c["sku"], c["proposed_value"]) for c in db.list_changes(run_id)}
    assert proposed == {
        ("price", "SKU-001", "99.00"),
        ("status", "SKU-014", "active"),
        ("restock", "SKU-008", "178"),
    }
    assert db.get_run(run_id)["status"] == "awaiting_review"


@pytest.mark.skipif(
    not HAS_REAL_MODEL,
    reason="no API key and no local Ollama; set one to exercise a real model",
)
def test_e1e_real_model_reaches_the_same_diagnosis(harness, store):
    """The one thing the rule-based planner cannot stand in for."""
    orchestrator, db = harness(llm=None, llm_provider="auto")
    assert orchestrator.llm.provider == REAL_PROVIDER
    run_id = run_to_review(
        orchestrator,
        "Revenue is down about 20% recently even though traffic is roughly flat. "
        "Find out why and fix it.",
    )
    changes = db.list_changes(run_id)
    proposed = {(c["action"], c["sku"]) for c in changes}
    assert ("price", "SKU-001") in proposed, "the price hike is the headline cause"
    assert ("status", "SKU-014") in proposed, "the hidden SKU is the second cause"
    assert ("restock", "SKU-019") not in proposed, "SKU-019 already has an open restock order"
    assert ("price", "SKU-019") not in proposed, "SKU-019 is out of stock; no discount"
    assert all(c["policy_decision"] == "ask" for c in changes), (
        "a real model's proposals should land inside the limits, not get blocked"
    )


@pytest.mark.skipif(not HAS_REAL_MODEL, reason="no real model available")
def test_e1f_real_model_report_is_grounded_and_honest(harness, store):
    """End to end with a real model, including the narrative it writes."""
    store.admin_set_faults(
        rate_limit_every=0, silent_price_fail_mode="always", status_lag_seconds=0.2
    )
    orchestrator, db = harness(llm=None, llm_provider="auto")
    run_id = run_to_review(orchestrator, "Revenue is down ~20% with flat traffic. Fix it.")
    orchestrator.review(run_id, [{"action": "approve"}])
    orchestrator.advance(run_id)

    report = db.get_run(run_id)["report"]
    assert report["outcome"] == "PARTIAL_FAILURE"
    assert report["grounding"]["ok"] is True, report["grounding"]["ungrounded_numbers"]
    assert "SKU-001" in report["narrative"]
    assert store.get_product("SKU-001")["price"] == 139.00
