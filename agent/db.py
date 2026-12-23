"""Durable run state (SQLite, stdlib only).

Every run, proposed change, approval, and trace event is written here before it
is acted on, so a paused run survives a restart of the agent process.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    request       TEXT NOT NULL,
    status        TEXT NOT NULL,
    stage         TEXT NOT NULL,
    outcome       TEXT,
    round         INTEGER NOT NULL DEFAULT 0,
    messages      TEXT NOT NULL DEFAULT '[]',
    context       TEXT NOT NULL DEFAULT '{}',
    report        TEXT,
    error         TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS proposed_changes (
    change_id       TEXT PRIMARY KEY,
    run_id          TEXT NOT NULL,
    round           INTEGER NOT NULL DEFAULT 0,
    action          TEXT NOT NULL,
    sku             TEXT NOT NULL,
    old_value       TEXT,
    proposed_value  TEXT NOT NULL,
    approved_value  TEXT,
    reason          TEXT NOT NULL DEFAULT '',
    evidence        TEXT NOT NULL DEFAULT '',
    policy_decision TEXT NOT NULL,
    policy_rules    TEXT NOT NULL DEFAULT '[]',
    policy_reason   TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL,
    attempts        INTEGER NOT NULL DEFAULT 0,
    verified_value  TEXT,
    error           TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id  TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL,
    change_id    TEXT NOT NULL,
    decision     TEXT NOT NULL,
    edited_value TEXT,
    comment      TEXT NOT NULL DEFAULT '',
    reviewer     TEXT NOT NULL DEFAULT 'human',
    created_at   TEXT NOT NULL,
    FOREIGN KEY (change_id) REFERENCES proposed_changes(change_id)
);

CREATE TABLE IF NOT EXISTS events (
    event_id   TEXT PRIMARY KEY,
    run_id     TEXT NOT NULL,
    seq        INTEGER NOT NULL,
    type       TEXT NOT NULL,
    stage      TEXT NOT NULL DEFAULT '',
    payload    TEXT NOT NULL DEFAULT '{}',
    latency_ms REAL,
    tokens_in  INTEGER,
    tokens_out INTEGER,
    created_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);

CREATE INDEX IF NOT EXISTS idx_changes_run ON proposed_changes(run_id);
CREATE INDEX IF NOT EXISTS idx_changes_sku ON proposed_changes(sku, created_at);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id, seq);
CREATE INDEX IF NOT EXISTS idx_approvals_change ON approvals(change_id);
"""


def utcnow() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class Database:
    """Thin repository over SQLite. One connection per operation, WAL mode."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._seq_lock = threading.Lock()
        with self.connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN")
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # ---------------------------------------------------------------- runs

    def create_run(self, request: str) -> str:
        run_id = new_id("run")
        now = utcnow()
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO runs (run_id, request, status, stage, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?)",
                (run_id, request, "running", "understand", now, now),
            )
        return run_id

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return _run_row(row) if row else None

    def list_runs(self, status: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM runs"
        args: tuple[Any, ...] = ()
        if status:
            sql += " WHERE status=?"
            args = (status,)
        sql += " ORDER BY created_at"
        with self.connect() as conn:
            return [_run_row(r) for r in conn.execute(sql, args).fetchall()]

    def update_run(self, run_id: str, **fields: Any) -> None:
        if not fields:
            return
        for key in ("messages", "context", "report"):
            if key in fields and not isinstance(fields[key], str | type(None)):
                fields[key] = json.dumps(fields[key])
        fields["updated_at"] = utcnow()
        assignments = ", ".join(f"{k}=?" for k in fields)
        with self.connect() as conn:
            conn.execute(
                f"UPDATE runs SET {assignments} WHERE run_id=?",
                (*fields.values(), run_id),
            )

    # ----------------------------------------------------- proposed changes

    def insert_change(self, run_id: str, **fields: Any) -> str:
        change_id = fields.pop("change_id", None) or new_id("chg")
        now = utcnow()
        fields.setdefault("policy_rules", [])
        fields["policy_rules"] = json.dumps(fields["policy_rules"])
        columns = ["change_id", "run_id", "created_at", "updated_at", *fields.keys()]
        values = [change_id, run_id, now, now, *fields.values()]
        placeholders = ",".join("?" * len(columns))
        with self.connect() as conn:
            conn.execute(
                f"INSERT INTO proposed_changes ({','.join(columns)}) VALUES ({placeholders})",
                values,
            )
        return change_id

    def update_change(self, change_id: str, **fields: Any) -> None:
        if not fields:
            return
        if "policy_rules" in fields and not isinstance(fields["policy_rules"], str):
            fields["policy_rules"] = json.dumps(fields["policy_rules"])
        fields["updated_at"] = utcnow()
        assignments = ", ".join(f"{k}=?" for k in fields)
        with self.connect() as conn:
            conn.execute(
                f"UPDATE proposed_changes SET {assignments} WHERE change_id=?",
                (*fields.values(), change_id),
            )

    def get_change(self, change_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM proposed_changes WHERE change_id=?", (change_id,)
            ).fetchone()
        return _change_row(row) if row else None

    def list_changes(self, run_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM proposed_changes WHERE run_id=? ORDER BY created_at", (run_id,)
            ).fetchall()
        return [_change_row(r) for r in rows]

    def list_changes_for_sku(self, sku: str, action: str) -> list[dict[str, Any]]:
        """Action history for a SKU across runs - evidence for repeat requests."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM proposed_changes WHERE sku=? AND action=? ORDER BY created_at",
                (sku, action),
            ).fetchall()
        return [_change_row(r) for r in rows]

    # ------------------------------------------------------------ approvals

    def insert_approval(
        self,
        run_id: str,
        change_id: str,
        decision: str,
        edited_value: str | None = None,
        comment: str = "",
        reviewer: str = "human",
    ) -> str:
        approval_id = new_id("apr")
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO approvals"
                " (approval_id, run_id, change_id, decision, edited_value, comment, reviewer,"
                "  created_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    approval_id,
                    run_id,
                    change_id,
                    decision,
                    edited_value,
                    comment,
                    reviewer,
                    utcnow(),
                ),
            )
        return approval_id

    def list_approvals(self, run_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM approvals WHERE run_id=? ORDER BY created_at", (run_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    # --------------------------------------------------------------- events

    def append_event(
        self,
        run_id: str,
        type: str,
        payload: dict[str, Any] | None = None,
        stage: str = "",
        latency_ms: float | None = None,
        tokens_in: int | None = None,
        tokens_out: int | None = None,
    ) -> str:
        event_id = new_id("evt")
        with self._seq_lock, self.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM events WHERE run_id=?", (run_id,)
            ).fetchone()
            conn.execute(
                "INSERT INTO events"
                " (event_id, run_id, seq, type, stage, payload, latency_ms, tokens_in,"
                "  tokens_out, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    event_id,
                    run_id,
                    int(row["m"]) + 1,
                    type,
                    stage,
                    json.dumps(payload or {}, default=str),
                    latency_ms,
                    tokens_in,
                    tokens_out,
                    utcnow(),
                ),
            )
        return event_id

    def list_events(self, run_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE run_id=? ORDER BY seq", (run_id,)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d["payload"])
            out.append(d)
        return out


def _run_row(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["messages"] = json.loads(d["messages"] or "[]")
    d["context"] = json.loads(d["context"] or "{}")
    d["report"] = json.loads(d["report"]) if d["report"] else None
    return d


def _change_row(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["policy_rules"] = json.loads(d["policy_rules"] or "[]")
    return d
