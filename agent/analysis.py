"""Snapshot loader and read-only SQL runner.

Raw store rows are never sent to the model. They are loaded once into a
per-run SQLite file; the model (and the deterministic diagnosis code) query it
with SELECTs and get back small, cited result sets.

What this runner protects against:
  * writes and schema changes - the connection is opened `mode=ro` and an
    sqlite3 authorizer rejects every action except SELECT/READ/FUNCTION, so
    INSERT/UPDATE/DELETE/ATTACH/PRAGMA are refused before execution;
  * multi-statement payloads - only one complete statement is accepted;
  * runaway queries - a progress handler aborts past `sql_timeout_s`;
  * oversized results - rows are capped at `sql_max_rows` and flagged truncated.

What it does NOT protect against: it is not an OS sandbox. SQLite runs in this
process, so a sufficiently exotic query can still consume CPU up to the
timeout, and any data loaded into the snapshot is readable by any query. There
is no memory limit and no process isolation. Treat it as a blast-radius
reducer over trusted-ish input, not as a security boundary.
"""

from __future__ import annotations

import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent.errors import AnalysisError
from agent.store_client import StoreClient

TABLES: dict[str, tuple[str, ...]] = {
    "products": (
        "id", "name", "category", "price", "unit_cost", "stock", "status",
        "supplier_max_restock",
    ),
    "metrics": ("date", "product_id", "page_views", "add_to_carts", "orders", "revenue"),
    "change_history": (
        "id", "timestamp", "product_id", "actor", "field", "old_value", "new_value", "note",
    ),
    "restock_orders": (
        "id", "product_id", "quantity", "unit_cost", "total_cost", "status", "created_at",
        "reason",
    ),
}

_ALLOWED_ACTIONS = frozenset(
    {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
)
_ALLOWED_FUNCTIONS = frozenset(
    {
        "abs", "avg", "cast", "coalesce", "count", "group_concat", "ifnull", "iif", "length",
        "lower", "max", "min", "nullif", "printf", "round", "substr", "sum", "total", "trim",
        "upper", "date", "julianday", "strftime", "replace", "instr", "typeof", "row_number",
        "rank", "dense_rank", "lag", "lead", "cume_dist", "ntile", "first_value", "last_value",
    }
)


@dataclass
class QueryResult:
    query_id: str
    sql: str
    purpose: str
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    elapsed_ms: float

    def to_payload(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "columns": self.columns,
            "rows": self.rows,
            "row_count": self.row_count,
            "truncated": self.truncated,
        }

    def dicts(self) -> list[dict[str, Any]]:
        return [dict(zip(self.columns, row, strict=True)) for row in self.rows]


@dataclass
class Snapshot:
    """Store data as of one point in time, queryable with read-only SQL."""

    db_path: Path
    fetched_at: str
    counts: dict[str, int]
    queries: dict[str, QueryResult] = field(default_factory=dict)
    _seq: int = 0

    def run_sql(
        self, sql: str, purpose: str = "", *, timeout_s: float = 5.0, max_rows: int = 200
    ) -> QueryResult:
        import time

        statement = sql.strip().rstrip(";").strip()
        if not statement:
            raise AnalysisError("Empty query.")
        if ";" in statement:
            raise AnalysisError("Only one SQL statement per call is allowed.")
        head = statement.lstrip("( \n\t").split(maxsplit=1)[0].lower()
        if head not in ("select", "with"):
            raise AnalysisError("Only SELECT (or WITH ... SELECT) queries are allowed.")

        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=timeout_s)
        deadline = time.monotonic() + timeout_s
        conn.set_authorizer(_authorizer)
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 2000)
        started = time.monotonic()
        try:
            cursor = conn.execute(statement)
            fetched = cursor.fetchmany(max_rows + 1)
            columns = [d[0] for d in (cursor.description or [])]
        except sqlite3.DatabaseError as exc:
            raise AnalysisError(f"Query rejected or failed: {exc}") from exc
        finally:
            conn.close()

        truncated = len(fetched) > max_rows
        rows = [list(r) for r in fetched[:max_rows]]
        self._seq += 1
        result = QueryResult(
            query_id=f"q{self._seq:03d}",
            sql=statement,
            purpose=purpose,
            columns=columns,
            rows=rows,
            row_count=len(rows),
            truncated=truncated,
            elapsed_ms=round((time.monotonic() - started) * 1000, 2),
        )
        self.queries[result.query_id] = result
        return result

    def scalar(self, sql: str, purpose: str = "") -> Any:
        result = self.run_sql(sql, purpose)
        if not result.rows or not result.rows[0]:
            return None
        return result.rows[0][0]


def _authorizer(action: int, arg1: str | None, arg2: str | None, *_rest: Any) -> int:
    if action not in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() not in _ALLOWED_FUNCTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_READ and arg1 not in TABLES:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def build_snapshot(client: StoreClient, directory: str | None = None) -> Snapshot:
    """Fetch the whole store once and materialize it as a read-only SQLite file."""
    from agent.db import utcnow

    data = {
        "products": client.list_products(),
        "metrics": client.list_metrics(),
        "change_history": client.list_change_history(),
        "restock_orders": client.list_restock_orders(),
    }
    target_dir = Path(directory or tempfile.mkdtemp(prefix="store-snapshot-"))
    target_dir.mkdir(parents=True, exist_ok=True)
    db_path = target_dir / "snapshot.db"
    if db_path.exists():
        db_path.unlink()

    conn = sqlite3.connect(db_path)
    try:
        for table, columns in TABLES.items():
            conn.execute(
                f"CREATE TABLE {table} ({', '.join(columns)})"
            )
            placeholders = ",".join("?" * len(columns))
            conn.executemany(
                f"INSERT INTO {table} VALUES ({placeholders})",
                [tuple(row.get(c) for c in columns) for row in data[table]],
            )
        conn.execute("CREATE INDEX idx_metrics ON metrics(product_id, date)")
        conn.commit()
    finally:
        conn.close()

    return Snapshot(
        db_path=db_path,
        fetched_at=utcnow(),
        counts={k: len(v) for k, v in data.items()},
    )
