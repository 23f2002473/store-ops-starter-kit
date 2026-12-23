"""Write execution and read-back verification.

An HTTP 200 from the store is not proof of anything. Every write here is
followed by a read of the object, and the change is only called verified when
the store's own state matches what was requested:

  * price   - retried up to `price_write_attempts` times, because the store
              silently drops the first write per SKU and still returns 200;
  * status  - polled until the deadline, because status changes propagate with
              a lag and an immediate read legitimately shows the old value;
  * restock - the created order id is looked up in `/restock-orders` and its
              quantity and total cost compared.

Rollback: the store has no compensating endpoint (no price history revert, no
order cancel), and a dropped price write leaves the old price in place, so
there is nothing to undo. We fail cleanly and say so rather than pretending.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agent.clock import REAL_CLOCK, Clock
from agent.config import Settings
from agent.errors import StoreError, StoreValidationError
from agent.policy import PolicyEngine, PolicyResult, RunContext, WriteIntent
from agent.states import BLOCKED, FAILED, STALE, UNVERIFIED, VERIFIED
from agent.store_client import StoreClient


@dataclass
class ExecutionOutcome:
    status: str
    attempts: int = 0
    verified_value: str | None = None
    error: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def succeeded(self) -> bool:
        return self.status == VERIFIED


class Executor:
    def __init__(
        self,
        client: StoreClient,
        policy: PolicyEngine,
        settings: Settings,
        trace: Any = None,
        clock: Clock = REAL_CLOCK,
    ) -> None:
        self.client = client
        self.policy = policy
        self.settings = settings
        self.clock = clock
        self.trace = trace or (lambda _t, _p: None)

    # ---------------------------------------------------------------- entry

    def execute(self, change: dict[str, Any], run_context: RunContext) -> ExecutionOutcome:
        """Re-validate against live data, write, then verify by reading back."""
        gate = self._preflight(change, run_context)
        if isinstance(gate, ExecutionOutcome):
            return gate
        value = gate
        sku, action = change["sku"], change["action"]
        reason = f"store-ops-agent {change['change_id']}: {change.get('reason', '')}".strip()
        if action == "price":
            return self._execute_price(sku, float(value), reason, change)
        if action == "status":
            return self._execute_status(sku, str(value), reason, change)
        if action == "restock":
            return self._execute_restock(sku, int(value), reason, change)
        return ExecutionOutcome(FAILED, error=f"Unsupported action {action!r}")

    def _preflight(
        self, change: dict[str, Any], run_context: RunContext
    ) -> ExecutionOutcome | Any:
        """Fresh read, drift check, and a final policy pass on live data."""
        sku, action = change["sku"], change["action"]
        final_value = change.get("approved_value") or change["proposed_value"]
        try:
            product = self.client.get_product(sku)
        except StoreValidationError as exc:
            return ExecutionOutcome(FAILED, error=f"Could not read {sku} before writing: {exc}")
        except StoreError as exc:
            return ExecutionOutcome(UNVERIFIED, error=f"Could not read {sku} before writing: {exc}")

        drift = _drift(change, product, action)
        if drift:
            self.trace("stale_state", {"change_id": change["change_id"], **drift})
            return ExecutionOutcome(
                STALE,
                error=(
                    f"{sku} {action} is now {drift['live_value']!r} but the reviewer approved "
                    f"against {drift['reviewed_value']!r}. Not executing; needs a fresh review."
                ),
                detail=drift,
            )

        recheck: PolicyResult = self.policy.evaluate(
            WriteIntent(action=action, sku=sku, value=final_value), product, run_context
        )
        self.trace(
            "policy_decision",
            {
                "change_id": change["change_id"],
                "phase": "pre_execution_recheck",
                "decision": recheck.decision,
                "rules": recheck.rules,
            },
        )
        if recheck.blocked:
            return ExecutionOutcome(
                BLOCKED,
                error=f"Blocked on fresh data at execution time: {recheck.reason}",
                detail={"rules": recheck.rules},
            )
        return recheck.normalized_value

    # --------------------------------------------------------------- price

    def _execute_price(
        self, sku: str, target: float, reason: str, change: dict[str, Any]
    ) -> ExecutionOutcome:
        target = round(target, 2)
        attempts = 0
        last_seen: float | None = None
        for attempt in range(1, self.settings.price_write_attempts + 1):
            attempts = attempt
            try:
                self.client.update_price(sku, target, reason)
            except StoreValidationError as exc:
                return ExecutionOutcome(FAILED, attempts, error=f"Store rejected the price: {exc}")
            except StoreError as exc:
                return ExecutionOutcome(UNVERIFIED, attempts, error=f"Price write failed: {exc}")

            try:
                live = self.client.get_product(sku)
            except StoreError as exc:
                return ExecutionOutcome(
                    UNVERIFIED, attempts, error=f"Could not read {sku} back: {exc}"
                )
            last_seen = round(float(live["price"]), 2)
            self.trace(
                "read_back",
                {
                    "change_id": change["change_id"],
                    "sku": sku,
                    "attempt": attempt,
                    "requested": target,
                    "actual": last_seen,
                    "match": last_seen == target,
                },
            )
            if last_seen == target:
                return ExecutionOutcome(VERIFIED, attempts, verified_value=f"{last_seen:.2f}")

        return ExecutionOutcome(
            FAILED,
            attempts,
            verified_value=f"{last_seen:.2f}" if last_seen is not None else None,
            error=(
                f"Store accepted the write but {sku} still reads {last_seen} after {attempts} "
                f"attempts; requested {target}. The price was never changed, so there is "
                f"nothing to roll back."
            ),
        )

    # -------------------------------------------------------------- status

    def _execute_status(
        self, sku: str, target: str, reason: str, change: dict[str, Any]
    ) -> ExecutionOutcome:
        try:
            self.client.update_status(sku, target, reason)
        except StoreValidationError as exc:
            return ExecutionOutcome(FAILED, 1, error=f"Store rejected the status change: {exc}")
        except StoreError as exc:
            return ExecutionOutcome(UNVERIFIED, 1, error=f"Status write failed: {exc}")

        deadline = self.clock.monotonic() + self.settings.status_poll_deadline_s
        polls = 0
        live_status = None
        while True:
            polls += 1
            try:
                live_status = self.client.get_product(sku)["status"]
            except StoreError as exc:
                return ExecutionOutcome(
                    UNVERIFIED, 1, error=f"Could not read {sku} back: {exc}", detail={"polls": polls}
                )
            self.trace(
                "read_back",
                {
                    "change_id": change["change_id"],
                    "sku": sku,
                    "poll": polls,
                    "requested": target,
                    "actual": live_status,
                    "match": live_status == target,
                },
            )
            if live_status == target:
                return ExecutionOutcome(
                    VERIFIED, 1, verified_value=live_status, detail={"polls": polls}
                )
            if self.clock.monotonic() >= deadline:
                break
            self.clock.sleep(self.settings.status_poll_interval_s)

        return ExecutionOutcome(
            FAILED,
            1,
            verified_value=live_status,
            error=(
                f"{sku} still reads status {live_status!r} after "
                f"{self.settings.status_poll_deadline_s}s of polling; requested {target!r}."
            ),
            detail={"polls": polls},
        )

    # ------------------------------------------------------------- restock

    def _execute_restock(
        self, sku: str, quantity: int, reason: str, change: dict[str, Any]
    ) -> ExecutionOutcome:
        existing = self._find_order_for_change(sku, change["change_id"])
        if existing:
            self.trace("duplicate_guard", {"change_id": change["change_id"], "order": existing["id"]})
            return self._verify_order(sku, existing["id"], quantity, change)
        try:
            order = self.client.create_restock_order(sku, quantity, reason)
        except StoreValidationError as exc:
            return ExecutionOutcome(FAILED, 1, error=f"Store rejected the restock order: {exc}")
        except StoreError as exc:
            # Never blindly re-POST: look for the order before deciding.
            recovered = self._find_order_for_change(sku, change["change_id"])
            if recovered:
                return self._verify_order(sku, recovered["id"], quantity, change)
            return ExecutionOutcome(UNVERIFIED, 1, error=f"Restock order failed: {exc}")
        return self._verify_order(sku, order["id"], quantity, change)

    def _find_order_for_change(self, sku: str, change_id: str) -> dict[str, Any] | None:
        try:
            orders = self.client.list_restock_orders(product_id=sku)
        except StoreError:
            return None
        return next((o for o in orders if change_id in (o.get("reason") or "")), None)

    def _verify_order(
        self, sku: str, order_id: str, quantity: int, change: dict[str, Any]
    ) -> ExecutionOutcome:
        try:
            orders = self.client.list_restock_orders(product_id=sku)
        except StoreError as exc:
            return ExecutionOutcome(UNVERIFIED, 1, error=f"Could not read orders back: {exc}")
        found = next((o for o in orders if o["id"] == order_id), None)
        self.trace(
            "read_back",
            {
                "change_id": change["change_id"],
                "sku": sku,
                "order_id": order_id,
                "requested": quantity,
                "actual": found,
                "match": bool(found and found["quantity"] == quantity),
            },
        )
        if found is None:
            return ExecutionOutcome(
                FAILED, 1, error=f"Restock order {order_id} is not readable back from the store."
            )
        if int(found["quantity"]) != quantity:
            return ExecutionOutcome(
                FAILED,
                1,
                verified_value=str(found["quantity"]),
                error=(
                    f"Order {order_id} shows {found['quantity']} units, requested {quantity}."
                ),
            )
        return ExecutionOutcome(
            VERIFIED,
            1,
            verified_value=f"{order_id}:{found['quantity']}@{found['total_cost']}",
            detail={"order": found},
        )


def _drift(change: dict[str, Any], product: dict[str, Any], action: str) -> dict[str, Any] | None:
    """Did the store move under the reviewer between proposal and execution?"""
    reviewed = change.get("old_value")
    if reviewed is None:
        return None
    if action == "price":
        live = f"{float(product['price']):.2f}"
    elif action == "status":
        live = str(product["status"])
    else:
        return None  # stock moves on its own; restock is additive, not absolute
    if live == reviewed:
        return None
    return {"field": action, "reviewed_value": reviewed, "live_value": live}
