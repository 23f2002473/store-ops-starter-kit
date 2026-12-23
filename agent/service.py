"""FastAPI service for the Store Operations Agent.

Runs alongside the mock store. Investigation and execution happen in a
background task; the client polls GET /runs/{id} and reviews through
POST /runs/{id}/review.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal

import uvicorn
from fastapi import BackgroundTasks, FastAPI, HTTPException
from pydantic import BaseModel, Field

from agent.approvals import ReviewError
from agent.config import Settings, load_settings
from agent.db import Database
from agent.orchestrator import Orchestrator
from agent.report import change_view


class StartRunIn(BaseModel):
    request: str = Field(..., description="The store manager's request, in plain language.")


class Decision(BaseModel):
    change_id: str | None = None
    action: Literal["approve", "edit", "reject"]
    value: Any | None = Field(None, description="Required for 'edit'. Re-validated by policy.")
    comment: str = ""
    reviewer: str = "human"


class ReviewIn(BaseModel):
    """Accepts a per-change list, or one batch decision covering everything pending."""

    decisions: list[Decision] | None = None
    action: Literal["approve", "edit", "reject"] | None = None
    value: Any | None = None
    comment: str = ""
    reviewer: str = "human"

    def to_list(self) -> list[dict[str, Any]]:
        if self.decisions:
            return [d.model_dump() for d in self.decisions]
        if self.action:
            return [
                Decision(
                    action=self.action,
                    value=self.value,
                    comment=self.comment,
                    reviewer=self.reviewer,
                ).model_dump()
            ]
        return []


def create_app(settings: Settings | None = None, orchestrator: Orchestrator | None = None):
    settings = settings or load_settings()
    db = Database(settings.db_path)
    orchestrator = orchestrator or Orchestrator(settings, db)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if os.environ.get("AGENT_SKIP_RECOVERY") != "1":
            recovered = orchestrator.recover()
            if recovered:
                print(f"[agent] reconciled {len(recovered)} interrupted run(s): {recovered}")
        yield

    app = FastAPI(
        title="Store Operations Agent",
        version="1.0.0",
        description=(
            "Investigates the store, proposes fixes, and applies approved changes through a "
            "deterministic policy and read-back verification."
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.db = db
    app.state.orchestrator = orchestrator
    _register_read_routes(app, db, settings, orchestrator)
    _register_write_routes(app, db, orchestrator)
    return app


def _register_read_routes(
    app: FastAPI, db: Database, settings: Settings, orchestrator: Orchestrator
) -> None:
    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "store": settings.store_base_url,
            "model": orchestrator.llm.describe,
            "db": settings.db_path,
        }

    @app.get("/runs")
    def list_runs() -> dict[str, Any]:
        return {
            "runs": [
                {
                    "run_id": r["run_id"],
                    "request": r["request"],
                    "status": r["status"],
                    "stage": r["stage"],
                    "outcome": r["outcome"],
                    "created_at": r["created_at"],
                }
                for r in db.list_runs()
            ]
        }

    @app.get("/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        run = _require_run(db, run_id)
        changes = [change_view(c) for c in db.list_changes(run_id)]
        return {
            "run_id": run_id,
            "request": run["request"],
            "status": run["status"],
            "stage": run["stage"],
            "outcome": run["outcome"],
            "error": run["error"],
            "windows": (run["context"] or {}).get("windows", {}),
            "pending_changes": [c for c in changes if c["status"] == "pending"],
            "decided_changes": [c for c in changes if c["status"] != "pending"],
            "created_at": run["created_at"],
            "updated_at": run["updated_at"],
        }

    @app.get("/runs/{run_id}/events")
    def get_events(run_id: str) -> dict[str, Any]:
        _require_run(db, run_id)
        return {"run_id": run_id, "events": db.list_events(run_id)}

    @app.get("/runs/{run_id}/report")
    def get_report(run_id: str) -> dict[str, Any]:
        run = _require_run(db, run_id)
        if run["report"] is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Run {run_id} is {run['status']} at stage {run['stage']}; no report yet."
                ),
            )
        return run["report"]


def _register_write_routes(app: FastAPI, db: Database, orchestrator: Orchestrator) -> None:
    @app.post("/runs", status_code=202)
    def start_run(body: StartRunIn, background: BackgroundTasks) -> dict[str, Any]:
        run_id = orchestrator.start_run(body.request)
        background.add_task(orchestrator.advance, run_id)
        return {"run_id": run_id, "status": "running"}

    @app.post("/runs/{run_id}/review")
    def review(run_id: str, body: ReviewIn, background: BackgroundTasks) -> dict[str, Any]:
        _require_run(db, run_id)
        try:
            result = orchestrator.review(run_id, body.to_list())
        except ReviewError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        background.add_task(orchestrator.advance, run_id)
        return result


def _require_run(db: Database, run_id: str) -> dict[str, Any]:
    run = db.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"No run {run_id}")
    return run


def build() -> FastAPI:
    return create_app()


def run() -> None:
    """Start the agent service (default port 8200)."""
    port = int(os.environ.get("AGENT_PORT", "8200"))
    uvicorn.run("agent.service:build", host="127.0.0.1", port=port, factory=True, reload=False)


if __name__ == "__main__":
    run()
