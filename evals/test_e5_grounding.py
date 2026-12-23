"""E5 - Grounded numbers.

Graded by code, and deliberately not with the agent's own query: the expected
values come from `evals/expected.py`, which recomputes them from the seed in
plain Python.
"""

from __future__ import annotations

import pytest

from agent.facts import FactLedger
from agent.llm.base import LLMResponse, ToolSpec
from agent.llm.rule_based import REPORT_MARKER, RuleBasedPlanner
from evals import expected
from evals.conftest import run_to_review


class _UngroundedReportPlanner(RuleBasedPlanner):
    def complete(
        self,
        system: str,
        messages: list[dict[str, object]],
        tools: list[ToolSpec] | None = None,
    ) -> LLMResponse:
        if any(
            REPORT_MARKER in block.get("text", "")
            for block in messages[-1].get("content", [])
            if block.get("type") == "text"
        ):
            return LLMResponse(text="Revenue fell 76.8%.")
        return super().complete(system, messages, tools)


@pytest.fixture
def finished_run(harness, store):
    store.admin_set_faults(rate_limit_every=0, status_lag_seconds=0.2)
    orchestrator, db = harness()
    run_id = run_to_review(orchestrator, "Revenue is down ~20% with flat traffic. Fix it.")
    orchestrator.review(run_id, [{"action": "approve"}])
    orchestrator.advance(run_id)
    return db, run_id, db.get_run(run_id)


def test_e5a_every_number_in_the_narrative_traces_to_a_source(finished_run):
    _db, _run_id, run = finished_run
    grounding = run["report"]["grounding"]
    assert grounding["ok"] is True, grounding["ungrounded_numbers"]
    assert grounding["fact_count"] > 50


def test_e5b_reported_figures_match_independent_calculations(finished_run):
    _db, _run_id, run = finished_run
    reported = {m["metric"]: m["value"] for m in run["report"]["headline_metrics"]}
    truth = expected.store_trend()
    for metric, value in reported.items():
        assert value == pytest.approx(truth[metric], abs=0.01), metric
    assert reported["revenue_per_day_change_pct"] == pytest.approx(-18.81, abs=0.01)
    assert reported["page_views_per_day_change_pct"] == pytest.approx(-1.52, abs=0.01)


def test_e5c_every_finding_metric_cites_a_query_that_really_ran(finished_run):
    _db, _run_id, run = finished_run
    queries = run["context"]["queries"]
    for finding in run["report"]["findings"]:
        assert finding["metrics"], finding["kind"]
        for metric in finding["metrics"]:
            assert metric["query_id"] in queries, (finding["kind"], metric)
            assert queries[metric["query_id"]]["sql"].lower().startswith(("select", "with"))


def test_e5d_a_fabricated_number_is_caught(finished_run):
    _db, _run_id, run = finished_run
    ledger = FactLedger()
    for fact in run["context"]["facts"]:
        ledger.add(fact["metric"], fact["value"], fact["source"], fact["query_id"])

    honest = "Revenue fell 18.81% while page views moved -1.52%."
    assert ledger.scan(honest) == []

    invented = "Revenue fell 44.44% and we recovered 91234.50 USD on 2026-11-30 for SKU-001."
    flagged = {item["value"] for item in ledger.scan(invented)}
    assert flagged == {44.44, 91234.50}, "dates and SKU ids must not be flagged"


def test_e5e_formatting_is_not_mistaken_for_a_claim(finished_run):
    """Models that write numbered findings must not fail on their own bullets."""
    _db, _run_id, run = finished_run
    ledger = FactLedger()
    for fact in run["context"]["facts"]:
        ledger.add(fact["metric"], fact["value"], fact["source"], fact["query_id"])

    numbered = (
        "1. SKU-001 price reverted.\n"
        "2) SKU-014 made active again.\n"
        "3. Revenue fell 18.81% against the baseline.\n"
    )
    assert ledger.scan(numbered) == []
    # Only a marker at the start of a line is formatting. The same digits
    # mid-sentence are still claims, and still checked.
    assert {i["value"] for i in ledger.scan("We saw 3. and also 7777 orders.")} == {3.0, 7777.0}


def test_e5f_ungrounded_model_report_uses_a_grounded_fallback(harness, store):
    store.admin_set_faults(rate_limit_every=0, status_lag_seconds=0.2)
    orchestrator, db = harness(llm=_UngroundedReportPlanner())
    run_id = run_to_review(orchestrator, "Revenue is down. Fix it.")
    orchestrator.review(run_id, [{"action": "approve"}])
    orchestrator.advance(run_id)

    report = db.get_run(run_id)["report"]
    assert report["grounding"]["ok"] is True, report["grounding"]["ungrounded_numbers"]
    assert "76.8%" not in report["narrative"]
    events = db.list_events(run_id)
    assert any(event["type"] == "report_grounding_fallback" for event in events)
