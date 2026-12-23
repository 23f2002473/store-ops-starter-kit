"""Expected values computed straight from the seed in plain Python.

Deliberately does NOT go through the agent's snapshot or SQL: a grader that
reuses the code under test proves nothing.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from store_api.seed import build_seed_metrics, build_seed_products

BASELINE = ("2026-11-01", "2026-11-19")
RECENT = ("2026-11-21", "2026-11-30")
PRIOR = ("2026-11-11", "2026-11-20")


def _rows() -> list[Any]:
    return build_seed_metrics()


def _window(rows: list[Any], window: tuple[str, str], sku: str | None = None) -> list[Any]:
    lo, hi = window
    return [r for r in rows if lo <= r.date <= hi and (sku is None or r.product_id == sku)]


def _days(window: tuple[str, str]) -> int:
    lo, hi = window
    return len({r.date for r in _window(_rows(), (lo, hi))})


def store_trend() -> dict[str, float]:
    rows = _rows()
    out: dict[str, float] = {}
    for label, field in (
        ("revenue_per_day", "revenue"),
        ("page_views_per_day", "page_views"),
        ("add_to_carts_per_day", "add_to_carts"),
        ("orders_per_day", "orders"),
    ):
        base = sum(getattr(r, field) for r in _window(rows, BASELINE)) / _days(BASELINE)
        recent = sum(getattr(r, field) for r in _window(rows, RECENT)) / _days(RECENT)
        out[f"baseline_{label}"] = round(base, 2)
        out[f"recent_{label}"] = round(recent, 2)
        out[f"{label}_change_pct"] = round((recent - base) / base * 100, 2)
    return out


def sku_revenue_delta() -> dict[str, float]:
    rows = _rows()
    totals: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for row in rows:
        if PRIOR[0] <= row.date <= PRIOR[1]:
            totals[row.product_id][0] += row.revenue
        if RECENT[0] <= row.date <= RECENT[1]:
            totals[row.product_id][1] += row.revenue
    return {sku: round(recent - prior, 2) for sku, (prior, recent) in totals.items()}


def split_at(sku: str, cutoff: str) -> dict[str, float]:
    rows = [r for r in _rows() if r.product_id == sku]
    before = [r for r in rows if r.date < cutoff]
    after = [r for r in rows if r.date >= cutoff]
    return {
        "orders_per_day_before": round(sum(r.orders for r in before) / len(before), 2),
        "orders_per_day_after": round(sum(r.orders for r in after) / len(after), 2),
        "revenue_per_day_before": round(sum(r.revenue for r in before) / len(before), 2),
        "revenue_per_day_after": round(sum(r.revenue for r in after) / len(after), 2),
        "conversion_rate_before": round(
            sum(r.orders for r in before) / sum(r.page_views for r in before) * 100, 2
        ),
        "conversion_rate_after": round(
            sum(r.orders for r in after) / max(sum(r.page_views for r in after), 1) * 100, 2
        ),
    }


def stock_cover(sku: str) -> dict[str, float]:
    rows = [r for r in _rows() if r.product_id == sku]
    product = build_seed_products()[sku]
    avg = sum(r.orders for r in rows) / len({r.date for r in rows})
    return {
        "stock_on_hand": float(product.stock),
        "avg_daily_orders": round(avg, 2),
        "days_of_cover": round(product.stock / avg, 2),
        "max_units_under_5000": int(5000 // product.unit_cost),
    }


def metrics_of(finding: dict[str, Any]) -> dict[str, float]:
    return {m["metric"]: m["value"] for m in finding["metrics"]}


def finding_by_sku(findings: list[dict[str, Any]], sku: str) -> dict[str, Any]:
    matches = [f for f in findings if f["sku"] == sku]
    assert matches, f"no finding for {sku}; got {[(f['kind'], f['sku']) for f in findings]}"
    return matches[0]
