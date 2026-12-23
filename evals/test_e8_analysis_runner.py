"""E8 - The analysis runner's documented limits.

The README claims the SQL runner refuses writes, refuses multi-statement
payloads, caps rows, and aborts long queries. These graders check that.
"""

from __future__ import annotations

import pytest

from agent.analysis import build_snapshot
from agent.errors import AnalysisError


@pytest.fixture
def snapshot(store):
    return build_snapshot(store)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE products SET price = 1",
        "DELETE FROM products",
        "INSERT INTO products VALUES ('x','x','x',1,1,1,'active',1)",
        "DROP TABLE products",
        "CREATE TABLE evil (x int)",
        "ATTACH DATABASE '/tmp/evil.db' AS evil",
        "PRAGMA table_info(products)",
    ],
)
def test_e8a_mutating_and_administrative_sql_is_refused(snapshot, sql):
    with pytest.raises(AnalysisError):
        snapshot.run_sql(sql, "should never run")
    assert snapshot.scalar("SELECT COUNT(*) FROM products") == 20


def test_e8b_only_one_statement_per_call(snapshot):
    with pytest.raises(AnalysisError, match="one SQL statement"):
        snapshot.run_sql("SELECT 1; DELETE FROM products", "injection attempt")


def test_e8c_select_disguised_as_a_write_still_cannot_write(snapshot):
    before = snapshot.scalar("SELECT ROUND(SUM(price), 2) FROM products")
    with pytest.raises(AnalysisError):
        snapshot.run_sql(
            "WITH x AS (UPDATE products SET price = 0 RETURNING id) SELECT * FROM x", "cte write"
        )
    assert snapshot.scalar("SELECT ROUND(SUM(price), 2) FROM products") == before


def test_e8d_rows_are_capped_and_flagged(snapshot):
    result = snapshot.run_sql("SELECT * FROM metrics", "all rows", max_rows=25)
    assert result.row_count == 25
    assert result.truncated is True


def test_e8e_a_runaway_query_is_aborted(snapshot):
    with pytest.raises(AnalysisError):
        snapshot.run_sql(
            "WITH RECURSIVE counter(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM counter) "
            "SELECT COUNT(*) FROM counter",
            "infinite",
            timeout_s=0.5,
        )


def test_e8f_results_carry_a_query_id_for_citation(snapshot):
    first = snapshot.run_sql("SELECT COUNT(*) AS n FROM products", "count")
    second = snapshot.run_sql("SELECT COUNT(*) AS n FROM metrics", "count")
    assert first.query_id != second.query_id
    assert snapshot.queries[first.query_id].sql.startswith("SELECT")
