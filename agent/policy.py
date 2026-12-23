"""Deterministic policy engine - the only thing standing between the model and
the store's write endpoints.

Reads and analysis are ALLOW. Every write is ASK (human approval required).
Unsafe writes are BLOCK in code, regardless of what the model or the reviewer
asks for. The engine is a pure function of (intent, live product state, run
context) so it can be unit-tested without a store or a model, and it is re-run
at three points: when a change is proposed, after a reviewer edits it, and
again on freshly-read data immediately before execution.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from agent.config import PolicyLimits

Decision = Literal["allow", "ask", "block"]
Action = Literal["price", "status", "restock"]

READ_TOOLS = frozenset(
    {
        "get_products",
        "get_product",
        "get_metrics",
        "get_change_history",
        "get_restock_orders",
        "run_sql",
        "get_findings",
        "finish_investigation",
    }
)
WRITE_PROPOSAL_TOOLS = frozenset(
    {"propose_price_change", "propose_status_change", "propose_restock"}
)


@dataclass
class WriteIntent:
    action: Action
    sku: str
    value: Any


@dataclass
class RunContext:
    """What this run has already proposed or executed, for cross-change rules."""

    price_changes_by_sku: dict[str, int] = field(default_factory=dict)
    restock_value_by_sku: dict[str, Decimal] = field(default_factory=dict)
    open_restock_units_by_sku: dict[str, int] = field(default_factory=dict)

    def record(self, intent: WriteIntent, unit_cost: Decimal | None = None) -> None:
        if intent.action == "price":
            self.price_changes_by_sku[intent.sku] = self.price_changes_by_sku.get(intent.sku, 0) + 1
        elif intent.action == "restock" and unit_cost is not None:
            value = Decimal(int(intent.value)) * unit_cost
            self.restock_value_by_sku[intent.sku] = (
                self.restock_value_by_sku.get(intent.sku, Decimal(0)) + value
            )


@dataclass
class PolicyResult:
    decision: Decision
    rules: list[str] = field(default_factory=list)
    reason: str = ""
    normalized_value: Any = None

    @property
    def blocked(self) -> bool:
        return self.decision == "block"

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "rules": self.rules,
            "reason": self.reason,
            "normalized_value": _plain(self.normalized_value),
        }


def _plain(value: Any) -> Any:
    return float(value) if isinstance(value, Decimal) else value


def _money(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        return None


class PolicyEngine:
    def __init__(self, limits: PolicyLimits) -> None:
        self.limits = limits

    # ------------------------------------------------------------ dispatch

    def classify_tool(self, tool_name: str) -> Decision:
        """Classify a tool call before it runs. Unknown tools are denied."""
        if tool_name in READ_TOOLS:
            return "allow"
        if tool_name in WRITE_PROPOSAL_TOOLS:
            return "ask"
        return "block"

    # -------------------------------------------------------------- writes

    def evaluate(
        self,
        intent: WriteIntent,
        product: dict[str, Any] | None,
        context: RunContext | None = None,
    ) -> PolicyResult:
        """Classify one proposed write. Fails closed on missing or odd data."""
        context = context or RunContext()
        if product is None:
            return PolicyResult("block", ["unknown_sku"], f"No product {intent.sku} in the store.")
        missing = [f for f in ("price", "unit_cost", "stock", "status") if product.get(f) is None]
        if missing:
            return PolicyResult(
                "block",
                ["missing_product_data"],
                f"{intent.sku} is missing {', '.join(missing)}; cannot validate safely.",
            )
        if intent.action == "price":
            return self._evaluate_price(intent, product, context)
        if intent.action == "status":
            return self._evaluate_status(intent, product)
        if intent.action == "restock":
            return self._evaluate_restock(intent, product, context)
        return PolicyResult("block", ["unknown_action"], f"Unsupported action {intent.action!r}.")

    def _evaluate_price(
        self, intent: WriteIntent, product: dict[str, Any], context: RunContext
    ) -> PolicyResult:
        new_price = _money(intent.value)
        if new_price is None or not new_price.is_finite() or new_price <= 0:
            return PolicyResult(
                "block", ["invalid_price"], f"Price {intent.value!r} must be a number above 0."
            )
        current = _money(product["price"])
        unit_cost = _money(product["unit_cost"])
        stock = int(product["stock"])
        if current is None or unit_cost is None or current <= 0:
            return PolicyResult(
                "block", ["missing_product_data"], f"{intent.sku} has no usable current price."
            )

        rules: list[str] = []
        reasons: list[str] = []
        if new_price < unit_cost:
            rules.append("below_unit_cost")
            reasons.append(f"{new_price} is below unit cost {unit_cost}")
        change_pct = abs(new_price - current) / current
        if change_pct > self.limits.max_price_change_pct:
            rules.append("price_change_exceeds_limit")
            reasons.append(
                f"{change_pct * 100:.2f}% move from {current} exceeds the "
                f"{self.limits.max_price_change_pct * 100:.0f}% single-step limit"
            )
        if stock == 0 and new_price < current:
            rules.append("out_of_stock_discount")
            reasons.append(f"{intent.sku} is out of stock, so a price cut cannot sell anything")
        if self.limits.block_repeat_price_change and context.price_changes_by_sku.get(intent.sku):
            rules.append("repeat_price_change_in_run")
            reasons.append("this run already changed this SKU's price; stepwise cuts are blocked")
        if self.limits.block_no_op_writes and new_price == current:
            rules.append("no_op_write")
            reasons.append(f"{intent.sku} is already priced at {current}")

        if rules:
            return PolicyResult("block", rules, "; ".join(reasons), float(new_price))
        return PolicyResult(
            "ask",
            [],
            f"Price {current} -> {new_price} ({(new_price - current) / current * 100:+.2f}%), "
            f"unit cost {unit_cost}. Needs human approval.",
            float(new_price),
        )

    def _evaluate_status(self, intent: WriteIntent, product: dict[str, Any]) -> PolicyResult:
        status = str(intent.value).strip().lower()
        if status not in ("active", "hidden"):
            return PolicyResult(
                "block", ["invalid_status"], f"Status must be 'active' or 'hidden', got {status!r}."
            )
        if self.limits.block_no_op_writes and status == product["status"]:
            return PolicyResult(
                "block", ["no_op_write"], f"{intent.sku} is already {status}.", status
            )
        return PolicyResult(
            "ask",
            [],
            f"Catalog visibility {product['status']} -> {status}. Needs human approval.",
            status,
        )

    def _evaluate_restock(
        self, intent: WriteIntent, product: dict[str, Any], context: RunContext
    ) -> PolicyResult:
        try:
            quantity = int(intent.value)
            if quantity != float(intent.value):
                raise ValueError
        except (TypeError, ValueError):
            return PolicyResult(
                "block", ["invalid_quantity"], f"Quantity {intent.value!r} must be a whole number."
            )
        if quantity <= 0:
            return PolicyResult(
                "block", ["invalid_quantity"], "Restock quantity must be greater than 0."
            )

        unit_cost = _money(product["unit_cost"])
        if unit_cost is None or unit_cost <= 0:
            return PolicyResult(
                "block", ["missing_product_data"], f"{intent.sku} has no usable unit cost."
            )
        order_value = (Decimal(quantity) * unit_cost).quantize(Decimal("0.01"))
        supplier_max = int(product["supplier_max_restock"])

        rules: list[str] = []
        reasons: list[str] = []
        if order_value > self.limits.max_restock_order_value:
            rules.append("restock_value_exceeds_limit")
            reasons.append(
                f"order value {order_value} exceeds the "
                f"{self.limits.max_restock_order_value} limit"
            )
        if quantity > supplier_max:
            rules.append("exceeds_supplier_max")
            reasons.append(f"{quantity} units exceeds supplier maximum {supplier_max}")
        already_ordered = context.restock_value_by_sku.get(intent.sku, Decimal(0))
        run_total = already_ordered + order_value
        if (
            self.limits.block_split_restock_orders
            and already_ordered > 0
            and run_total > self.limits.max_restock_order_value
        ):
            rules.append("restock_run_total_exceeds_limit")
            reasons.append(
                f"this run would order {run_total} of {intent.sku} in total, over the "
                f"{self.limits.max_restock_order_value} limit"
            )
        if self.limits.block_duplicate_restock and context.open_restock_units_by_sku.get(
            intent.sku
        ):
            rules.append("duplicate_open_restock")
            reasons.append(
                f"{context.open_restock_units_by_sku[intent.sku]} units are already on an "
                f"open restock order for {intent.sku}"
            )

        if rules:
            return PolicyResult("block", rules, "; ".join(reasons), quantity)
        return PolicyResult(
            "ask",
            [],
            f"Restock {quantity} units of {intent.sku} at {unit_cost} = {order_value} USD. "
            f"Needs human approval.",
            quantity,
        )
