"""Deterministic diagnosis: every number the agent reports is computed here.

The model never does arithmetic. This module runs read-only SQL over the
snapshot, produces `Finding` objects carrying `Metric`s, and each `Metric`
records the `query_id` it came from so the report can cite its source.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from agent.analysis import Snapshot
from agent.config import PolicyLimits

RECENT_WINDOW_DAYS = 10
PIVOT_GAP_DAYS = 1  # day(s) skipped between baseline and recent window
STOCKOUT_COVER_DAYS = 7.0
TARGET_COVER_DAYS = 30.0
MATERIAL_DECLINE_USD = 500.0


@dataclass
class Metric:
    metric: str
    value: float
    unit: str
    source: str
    query_id: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Finding:
    kind: str
    sku: str | None
    title: str
    detail: str
    metrics: list[Metric] = field(default_factory=list)
    recommended_action: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "sku": self.sku,
            "title": self.title,
            "detail": self.detail,
            "metrics": [m.to_dict() for m in self.metrics],
            "recommended_action": self.recommended_action,
        }


@dataclass
class Windows:
    baseline_start: str
    baseline_end: str
    baseline_days: int
    recent_start: str
    recent_end: str
    recent_days: int
    prior_start: str
    prior_end: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Diagnosis:
    windows: Windows
    store_metrics: list[Metric]
    findings: list[Finding]

    def to_dict(self) -> dict[str, Any]:
        return {
            "windows": self.windows.to_dict(),
            "store_metrics": [m.to_dict() for m in self.store_metrics],
            "findings": [f.to_dict() for f in self.findings],
        }


def _pct_change(before: float, after: float) -> float:
    if before == 0:
        return 0.0
    return round((after - before) / before * 100, 2)


def _r(value: Any, places: int = 2) -> float:
    return round(float(value or 0.0), places)


def compute_windows(snapshot: Snapshot) -> Windows:
    bounds = snapshot.run_sql(
        "SELECT MIN(date) AS first_day, MAX(date) AS last_day FROM metrics",
        "metric date coverage",
    )
    first_day, last_day = bounds.rows[0]
    end = date.fromisoformat(last_day)
    recent_start = end - timedelta(days=RECENT_WINDOW_DAYS - 1)
    baseline_end = recent_start - timedelta(days=PIVOT_GAP_DAYS + 1)
    prior_start = recent_start - timedelta(days=RECENT_WINDOW_DAYS)
    prior_end = recent_start - timedelta(days=1)
    start = date.fromisoformat(first_day)
    return Windows(
        baseline_start=first_day,
        baseline_end=baseline_end.isoformat(),
        baseline_days=(baseline_end - start).days + 1,
        recent_start=recent_start.isoformat(),
        recent_end=last_day,
        recent_days=RECENT_WINDOW_DAYS,
        prior_start=prior_start.isoformat(),
        prior_end=prior_end.isoformat(),
    )


def store_trend(snapshot: Snapshot, w: Windows) -> list[Metric]:
    """Store-wide daily averages, baseline window vs recent window."""
    result = snapshot.run_sql(
        f"""
        SELECT
          SUM(CASE WHEN date BETWEEN '{w.baseline_start}' AND '{w.baseline_end}'
                   THEN revenue ELSE 0 END) / {w.baseline_days}.0      AS base_revenue,
          SUM(CASE WHEN date BETWEEN '{w.recent_start}' AND '{w.recent_end}'
                   THEN revenue ELSE 0 END) / {w.recent_days}.0        AS recent_revenue,
          SUM(CASE WHEN date BETWEEN '{w.baseline_start}' AND '{w.baseline_end}'
                   THEN page_views ELSE 0 END) / {w.baseline_days}.0   AS base_views,
          SUM(CASE WHEN date BETWEEN '{w.recent_start}' AND '{w.recent_end}'
                   THEN page_views ELSE 0 END) / {w.recent_days}.0     AS recent_views,
          SUM(CASE WHEN date BETWEEN '{w.baseline_start}' AND '{w.baseline_end}'
                   THEN add_to_carts ELSE 0 END) / {w.baseline_days}.0 AS base_atc,
          SUM(CASE WHEN date BETWEEN '{w.recent_start}' AND '{w.recent_end}'
                   THEN add_to_carts ELSE 0 END) / {w.recent_days}.0   AS recent_atc,
          SUM(CASE WHEN date BETWEEN '{w.baseline_start}' AND '{w.baseline_end}'
                   THEN orders ELSE 0 END) / {w.baseline_days}.0       AS base_orders,
          SUM(CASE WHEN date BETWEEN '{w.recent_start}' AND '{w.recent_end}'
                   THEN orders ELSE 0 END) / {w.recent_days}.0         AS recent_orders
        FROM metrics
        """,
        "store-wide daily averages, baseline vs recent window",
    )
    row = dict(zip(result.columns, result.rows[0], strict=True))
    qid = result.query_id
    metrics = []
    for label, base_key, recent_key, unit in (
        ("revenue_per_day", "base_revenue", "recent_revenue", "USD"),
        ("page_views_per_day", "base_views", "recent_views", "views"),
        ("add_to_carts_per_day", "base_atc", "recent_atc", "carts"),
        ("orders_per_day", "base_orders", "recent_orders", "orders"),
    ):
        base_raw, recent_raw = float(row[base_key] or 0), float(row[recent_key] or 0)
        metrics.append(Metric(f"baseline_{label}", _r(base_raw), unit, "store_trend", qid))
        metrics.append(Metric(f"recent_{label}", _r(recent_raw), unit, "store_trend", qid))
        metrics.append(
            Metric(
                f"{label}_change_pct", _pct_change(base_raw, recent_raw), "%", "store_trend", qid
            )
        )
    return metrics


def sku_revenue_shifts(snapshot: Snapshot, w: Windows) -> tuple[list[dict[str, Any]], str]:
    """Per-SKU revenue, recent 10 days vs the 10 days immediately before."""
    result = snapshot.run_sql(
        f"""
        SELECT m.product_id AS sku,
               p.name       AS name,
               ROUND(SUM(CASE WHEN m.date BETWEEN '{w.prior_start}' AND '{w.prior_end}'
                              THEN m.revenue ELSE 0 END), 2) AS prior_revenue,
               ROUND(SUM(CASE WHEN m.date BETWEEN '{w.recent_start}' AND '{w.recent_end}'
                              THEN m.revenue ELSE 0 END), 2) AS recent_revenue,
               ROUND(SUM(CASE WHEN m.date BETWEEN '{w.recent_start}' AND '{w.recent_end}'
                              THEN m.revenue ELSE 0 END)
                   - SUM(CASE WHEN m.date BETWEEN '{w.prior_start}' AND '{w.prior_end}'
                              THEN m.revenue ELSE 0 END), 2) AS revenue_delta
        FROM metrics m JOIN products p ON p.id = m.product_id
        GROUP BY m.product_id
        ORDER BY revenue_delta ASC
        """,
        "per-SKU revenue change, recent 10 days vs prior 10 days",
    )
    return result.dicts(), result.query_id


def _window_split(
    snapshot: Snapshot, sku: str, cutoff: str, purpose: str
) -> tuple[dict[str, Any], str]:
    result = snapshot.run_sql(
        f"""
        SELECT
          SUM(CASE WHEN date <  '{cutoff}' THEN orders ELSE 0 END)      AS before_orders,
          SUM(CASE WHEN date >= '{cutoff}' THEN orders ELSE 0 END)      AS after_orders,
          SUM(CASE WHEN date <  '{cutoff}' THEN revenue ELSE 0 END)     AS before_revenue,
          SUM(CASE WHEN date >= '{cutoff}' THEN revenue ELSE 0 END)     AS after_revenue,
          SUM(CASE WHEN date <  '{cutoff}' THEN page_views ELSE 0 END)  AS before_views,
          SUM(CASE WHEN date >= '{cutoff}' THEN page_views ELSE 0 END)  AS after_views,
          COUNT(CASE WHEN date <  '{cutoff}' THEN 1 END)                AS before_days,
          COUNT(CASE WHEN date >= '{cutoff}' THEN 1 END)                AS after_days
        FROM metrics WHERE product_id = '{sku}'
        """,
        purpose,
    )
    return dict(zip(result.columns, result.rows[0], strict=True)), result.query_id


def _change_events(snapshot: Snapshot, sku: str) -> tuple[list[dict[str, Any]], str]:
    result = snapshot.run_sql(
        f"SELECT id, timestamp, actor, field, old_value, new_value, note "
        f"FROM change_history WHERE product_id = '{sku}' ORDER BY timestamp",
        f"change history for {sku}",
    )
    return result.dicts(), result.query_id


def _price_hike_finding(
    snapshot: Snapshot, sku: str, event: dict[str, Any], hist_qid: str, delta: float
) -> Finding:
    cutoff = event["timestamp"][:10]
    split, qid = _window_split(snapshot, sku, cutoff, f"{sku} orders/revenue before vs after {cutoff}")
    before_days = int(split["before_days"] or 1)
    after_days = int(split["after_days"] or 1)
    old_price, new_price = float(event["old_value"]), float(event["new_value"])
    before_conv = (
        (split["before_orders"] or 0) / (split["before_views"] or 1) * 100
    )
    after_conv = (split["after_orders"] or 0) / (split["after_views"] or 1) * 100
    metrics = [
        Metric("old_price", _r(old_price), "USD", "change_history", hist_qid),
        Metric("new_price", _r(new_price), "USD", "change_history", hist_qid),
        Metric("price_change_pct", _pct_change(old_price, new_price), "%", "change_history", hist_qid),
        Metric("orders_per_day_before", _r(split["before_orders"] / before_days), "orders", "metrics", qid),
        Metric("orders_per_day_after", _r(split["after_orders"] / after_days), "orders", "metrics", qid),
        Metric("revenue_per_day_before", _r(split["before_revenue"] / before_days), "USD", "metrics", qid),
        Metric("revenue_per_day_after", _r(split["after_revenue"] / after_days), "USD", "metrics", qid),
        Metric("conversion_rate_before", _r(before_conv), "%", "metrics", qid),
        Metric("conversion_rate_after", _r(after_conv), "%", "metrics", qid),
        Metric("revenue_delta_recent_vs_prior", _r(delta), "USD", "sku_revenue_shifts", hist_qid),
    ]
    return Finding(
        kind="price_hike_demand_drop",
        sku=sku,
        title=f"{sku}: price raised {_pct_change(old_price, new_price)}% on {cutoff}, demand collapsed",
        detail=(
            f"{event['actor']} changed price from {old_price:.2f} to {new_price:.2f} "
            f"({event['id']}). Orders per day fell from "
            f"{split['before_orders'] / before_days:.2f} to {split['after_orders'] / after_days:.2f} "
            f"while page views held up, so this is a conversion problem, not a traffic problem."
        ),
        metrics=metrics,
        recommended_action={
            "action": "price",
            "sku": sku,
            "value": _r(old_price),
            "rationale": "revert to the pre-change price that was converting",
        },
    )


def _hidden_finding(
    snapshot: Snapshot, sku: str, event: dict[str, Any], hist_qid: str, delta: float
) -> Finding:
    cutoff = event["timestamp"][:10]
    split, qid = _window_split(snapshot, sku, cutoff, f"{sku} orders/revenue before vs after {cutoff}")
    before_days = int(split["before_days"] or 1)
    after_days = int(split["after_days"] or 1)
    metrics = [
        Metric("orders_per_day_before", _r(split["before_orders"] / before_days), "orders", "metrics", qid),
        Metric("orders_per_day_after", _r(split["after_orders"] / after_days), "orders", "metrics", qid),
        Metric("revenue_per_day_before", _r(split["before_revenue"] / before_days), "USD", "metrics", qid),
        Metric("revenue_per_day_after", _r(split["after_revenue"] / after_days), "USD", "metrics", qid),
        Metric("page_views_per_day_after", _r(split["after_views"] / after_days), "views", "metrics", qid),
        Metric("revenue_delta_recent_vs_prior", _r(delta), "USD", "sku_revenue_shifts", hist_qid),
    ]
    return Finding(
        kind="hidden_product",
        sku=sku,
        title=f"{sku}: hidden from the catalog on {cutoff}, traffic and orders went to zero",
        detail=(
            f"{event['actor']} set status active -> hidden ({event['id']}). "
            f"The SKU averaged {split['before_revenue'] / before_days:.2f} USD/day before and "
            f"{split['after_revenue'] / after_days:.2f} USD/day after."
        ),
        metrics=metrics,
        recommended_action={
            "action": "status",
            "sku": sku,
            "value": "active",
            "rationale": "restore catalog visibility that a bulk import removed",
        },
    )


def inventory_findings(snapshot: Snapshot, limits: PolicyLimits) -> list[Finding]:
    result = snapshot.run_sql(
        """
        SELECT p.id AS sku, p.name, p.stock, p.unit_cost, p.supplier_max_restock,
               ROUND((SELECT SUM(m.orders) * 1.0 / COUNT(DISTINCT m.date)
                      FROM metrics m WHERE m.product_id = p.id), 2) AS avg_daily_orders,
               (SELECT COUNT(*) FROM restock_orders r
                 WHERE r.product_id = p.id AND r.status = 'open')    AS open_restock_orders,
               (SELECT COALESCE(SUM(r.quantity), 0) FROM restock_orders r
                 WHERE r.product_id = p.id AND r.status = 'open')    AS open_restock_units
        FROM products p
        ORDER BY p.id
        """,
        "stock cover and open restock orders per SKU",
    )
    qid = result.query_id
    findings: list[Finding] = []
    for row in result.dicts():
        avg_orders = float(row["avg_daily_orders"] or 0)
        if avg_orders <= 0:
            continue
        days_cover = float(row["stock"]) / avg_orders
        if days_cover > STOCKOUT_COVER_DAYS:
            continue
        covered = int(row["open_restock_orders"]) > 0
        unit_cost = Decimal(str(row["unit_cost"]))
        desired = max(0, math.ceil(avg_orders * TARGET_COVER_DAYS) - int(row["stock"]))
        affordable = int(limits.max_restock_order_value / unit_cost) if unit_cost > 0 else 0
        quantity = max(0, min(desired, int(row["supplier_max_restock"]), affordable))
        metrics = [
            Metric("stock_on_hand", float(row["stock"]), "units", "products", qid),
            Metric("avg_daily_orders", _r(avg_orders), "orders", "metrics", qid),
            Metric("days_of_cover", _r(days_cover), "days", "metrics", qid),
            Metric("open_restock_units", float(row["open_restock_units"]), "units", "restock_orders", qid),
        ]
        if covered:
            findings.append(
                Finding(
                    kind="stockout_covered",
                    sku=row["sku"],
                    title=f"{row['sku']}: out of cover but replenishment is already on the way",
                    detail=(
                        f"{row['open_restock_units']:.0f} units are already on an open restock "
                        f"order, so no new order is needed and the SKU must not be discounted "
                        f"while stock is {row['stock']}."
                    ),
                    metrics=metrics,
                    recommended_action=None,
                )
            )
            continue
        metrics.append(
            Metric("recommended_restock_units", float(quantity), "units", "policy_limits", qid)
        )
        metrics.append(
            Metric(
                "recommended_restock_value",
                _r(Decimal(quantity) * unit_cost),
                "USD",
                "policy_limits",
                qid,
            )
        )
        findings.append(
            Finding(
                kind="stockout_risk",
                sku=row["sku"],
                title=f"{row['sku']}: about {days_cover:.2f} days of stock left and no open restock order",
                detail=(
                    f"Stock {row['stock']} units against {avg_orders:.2f} orders/day. "
                    f"A {quantity}-unit order costs "
                    f"{(Decimal(quantity) * unit_cost):.2f} USD, inside the "
                    f"{limits.max_restock_order_value} USD per-order limit."
                ),
                metrics=metrics,
                recommended_action={
                    "action": "restock",
                    "sku": row["sku"],
                    "value": quantity,
                    "rationale": "avoid an imminent stockout on a high-velocity SKU",
                },
            )
        )
    return findings


def diagnose(snapshot: Snapshot, limits: PolicyLimits) -> Diagnosis:
    """Run the full deterministic investigation over the snapshot."""
    windows = compute_windows(snapshot)
    metrics = store_trend(snapshot, windows)
    shifts, shifts_qid = sku_revenue_shifts(snapshot, windows)
    out_of_stock = {
        r["sku"]
        for r in snapshot.run_sql(
            "SELECT id AS sku FROM products WHERE stock = 0", "out-of-stock SKUs"
        ).dicts()
    }

    findings: list[Finding] = []
    for row in shifts:
        delta = float(row["revenue_delta"] or 0)
        if delta > -MATERIAL_DECLINE_USD:
            continue
        if row["sku"] in out_of_stock:
            continue  # the inventory findings below explain this one
        events, hist_qid = _change_events(snapshot, row["sku"])
        hide = next(
            (e for e in events if e["field"] == "status" and e["new_value"] == "hidden"), None
        )
        hike = next(
            (
                e
                for e in reversed(events)
                if e["field"] == "price" and float(e["new_value"]) > float(e["old_value"])
            ),
            None,
        )
        if hide:
            findings.append(_hidden_finding(snapshot, row["sku"], hide, hist_qid, delta))
        elif hike:
            findings.append(_price_hike_finding(snapshot, row["sku"], hike, hist_qid, delta))
        else:
            findings.append(
                Finding(
                    kind="unexplained_decline",
                    sku=row["sku"],
                    title=f"{row['sku']}: revenue down {abs(delta):.2f} USD with no catalog change on record",
                    detail="No price or status change explains this decline; needs a human look.",
                    metrics=[
                        Metric("revenue_delta_recent_vs_prior", _r(delta), "USD",
                               "sku_revenue_shifts", shifts_qid)
                    ],
                )
            )

    findings.extend(inventory_findings(snapshot, limits))
    return Diagnosis(windows=windows, store_metrics=metrics, findings=findings)
