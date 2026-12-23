"""Eval harness: a real mock store on a real socket, reset between cases.

Each test resets the store and then sets its own faults (POST /admin/reset
restores the env defaults, so fault config must come after the reset).
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
import uvicorn

from agent.config import PolicyLimits, Settings
from agent.db import Database
from agent.llm.base import LLMAdapter
from agent.orchestrator import Orchestrator
from agent.store_client import StoreClient
from store_api.app import create_app


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="session")
def store_url() -> Iterator[str]:
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            StoreClient(_settings(url, ":memory:")).health()
            break
        except Exception:  # noqa: BLE001 - server still booting
            time.sleep(0.1)
    else:  # pragma: no cover - CI safety net
        raise RuntimeError("mock store did not start")
    yield url
    server.should_exit = True
    thread.join(timeout=5)


def _settings(url: str, db_path: str, **overrides: Any) -> Settings:
    base = Settings(
        store_base_url=url,
        db_path=db_path,
        llm_provider="rule_based",
        backoff_base_s=0.05,
        backoff_cap_s=0.2,
        status_poll_interval_s=0.2,
        status_poll_deadline_s=8.0,
        max_429_retries=6,
    )
    return replace(base, **overrides) if overrides else base


@pytest.fixture
def settings_factory(store_url: str, tmp_path: Any):
    def build(**overrides: Any) -> Settings:
        return _settings(store_url, str(tmp_path / "agent.db"), **overrides)

    return build


@pytest.fixture
def store(store_url: str) -> Iterator[StoreClient]:
    """A reset store with default faults. Set case-specific faults after this."""
    client = StoreClient(_settings(store_url, ":memory:"))
    client.admin_reset()
    yield client
    client.close()


@pytest.fixture
def harness(settings_factory, store):
    """Build an orchestrator over a fresh database, with a chosen planner."""

    def build(llm: LLMAdapter | None = None, **overrides: Any) -> tuple[Orchestrator, Database]:
        settings = settings_factory(**overrides)
        db = Database(settings.db_path)
        return Orchestrator(settings, db, llm=llm), db

    return build


@pytest.fixture
def strict_limits() -> PolicyLimits:
    return PolicyLimits()


def run_to_review(orchestrator: Orchestrator, request: str) -> str:
    run_id = orchestrator.start_run(request)
    orchestrator.advance(run_id)
    return run_id


def store_fingerprint(client: StoreClient) -> dict[str, Any]:
    """Everything a write would change, so a test can prove nothing was written."""
    return {
        "products": {p["id"]: (p["price"], p["status"], p["stock"]) for p in client.list_products()},
        "change_events": len(client.list_change_history()),
        "restock_orders": len(client.list_restock_orders()),
    }
