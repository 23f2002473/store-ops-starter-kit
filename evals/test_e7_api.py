"""E7 - The FastAPI contract: run, poll, review, report, events."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agent.service import create_app

REQUEST = "Revenue is down about 20% recently even though traffic is roughly flat. Fix it."


@pytest.fixture
def client(harness, store, monkeypatch):
    monkeypatch.setenv("AGENT_SKIP_RECOVERY", "1")
    store.admin_set_faults(rate_limit_every=0, status_lag_seconds=0.2)
    orchestrator, db = harness()
    with TestClient(create_app(orchestrator.settings, orchestrator)) as test_client:
        yield test_client, db


def test_e7a_full_api_round_trip(client):
    api, _db = client

    started = api.post("/runs", json={"request": REQUEST})
    assert started.status_code == 202
    run_id = started.json()["run_id"]

    state = api.get(f"/runs/{run_id}").json()
    assert state["status"] == "awaiting_review"
    assert state["stage"] == "review"
    assert {c["sku"] for c in state["pending_changes"]} == {"SKU-001", "SKU-014", "SKU-008"}
    assert state["windows"]["recent_end"] == "2026-11-30"

    too_early = api.get(f"/runs/{run_id}/report")
    assert too_early.status_code == 409

    events = api.get(f"/runs/{run_id}/events").json()["events"]
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert {"run_started", "analysis_complete", "proposal_recorded", "awaiting_review"} <= {
        e["type"] for e in events
    }

    reviewed = api.post(f"/runs/{run_id}/review", json={"action": "approve"})
    assert reviewed.status_code == 200
    assert len(reviewed.json()["decisions"]) == 3

    report = api.get(f"/runs/{run_id}/report")
    assert report.status_code == 200
    body = report.json()
    assert body["outcome"] == "SUCCESS"
    assert body["grounding"]["ok"] is True
    assert len(body["verified_changes"]) == 3
    assert body["narrative"]


def test_e7b_per_change_review_payload(client):
    api, _db = client
    run_id = api.post("/runs", json={"request": REQUEST}).json()["run_id"]
    pending = api.get(f"/runs/{run_id}").json()["pending_changes"]
    by_action = {c["action"]: c for c in pending}

    response = api.post(
        f"/runs/{run_id}/review",
        json={
            "decisions": [
                {"change_id": by_action["price"]["change_id"], "action": "approve"},
                {"change_id": by_action["status"]["change_id"], "action": "edit",
                 "value": "hidden", "comment": "leave it hidden"},
                {"change_id": by_action["restock"]["change_id"], "action": "reject",
                 "comment": "warehouse is full"},
            ]
        },
    )
    assert response.status_code == 200
    decisions = {d["change_id"]: d for d in response.json()["decisions"]}
    edited = decisions[by_action["status"]["change_id"]]
    assert edited["blocked"] is True, "hidden -> hidden is a no-op write"
    assert "no_op_write" in edited["rules"]


def test_e7c_second_review_of_a_decided_change_is_409(client):
    api, _db = client
    run_id = api.post("/runs", json={"request": REQUEST}).json()["run_id"]
    assert api.post(f"/runs/{run_id}/review", json={"action": "approve"}).status_code == 200
    again = api.post(f"/runs/{run_id}/review", json={"action": "approve"})
    assert again.status_code == 409


def test_e7d_unknown_run_is_404(client):
    api, _db = client
    assert api.get("/runs/run_does_not_exist").status_code == 404
    assert api.get("/runs/run_does_not_exist/report").status_code == 404
