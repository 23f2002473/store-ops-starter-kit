"""HTTP client for the mock store, with bounded 429 retry.

This is the only module that knows the store's URLs. Everything above it works
with typed dicts. Retries are handled here so the agent loop never sees a
transient 429; non-retryable failures (404/422) are raised immediately.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

import httpx

from agent.clock import REAL_CLOCK, Clock
from agent.config import Settings
from agent.errors import RateLimitExhaustedError, StoreError, StoreValidationError

TraceHook = Callable[[str, dict[str, Any]], None]


class StoreClient:
    def __init__(
        self,
        settings: Settings,
        trace: TraceHook | None = None,
        clock: Clock = REAL_CLOCK,
        client: httpx.Client | None = None,
    ) -> None:
        self.settings = settings
        self._trace = trace or (lambda _t, _p: None)
        self._clock = clock
        self._client = client or httpx.Client(
            base_url=settings.store_base_url, timeout=settings.http_timeout_s
        )

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------ transport

    def _backoff_seconds(self, attempt: int, retry_after: str | None) -> float:
        """Honour Retry-After when the store sends one, bounded by backoff_cap_s;
        otherwise exponential backoff with a little jitter."""
        if retry_after:
            try:
                return min(max(0.0, float(retry_after)), self.settings.backoff_cap_s)
            except ValueError:
                pass
        base = min(self.settings.backoff_base_s * (2 ** (attempt - 1)), self.settings.backoff_cap_s)
        return base + random.uniform(0, 0.1 * base)

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Send one store request, retrying 429 with bounded backoff."""
        attempts = 0
        while True:
            attempts += 1
            started = self._clock.monotonic()
            try:
                response = self._client.request(method, path, **kwargs)
            except httpx.HTTPError as exc:  # network-level failure
                raise StoreError(f"{method} {path} failed: {exc}", retryable=False) from exc
            latency_ms = (self._clock.monotonic() - started) * 1000

            if response.status_code == 429:
                if attempts > self.settings.max_429_retries:
                    self._trace(
                        "store_rate_limited",
                        {"method": method, "path": path, "attempts": attempts, "gave_up": True},
                    )
                    raise RateLimitExhaustedError(
                        f"{method} {path}: still rate limited after {attempts} attempts",
                        status_code=429,
                        retryable=True,
                    )
                delay = self._backoff_seconds(attempts, response.headers.get("Retry-After"))
                self._trace(
                    "store_retry",
                    {
                        "method": method,
                        "path": path,
                        "status": 429,
                        "attempt": attempts,
                        "sleep_s": round(delay, 3),
                        "retry_after": response.headers.get("Retry-After"),
                    },
                )
                self._clock.sleep(delay)
                continue

            self._trace(
                "store_call",
                {
                    "method": method,
                    "path": path,
                    "params": kwargs.get("params"),
                    "json": kwargs.get("json"),
                    "status": response.status_code,
                    "attempts": attempts,
                    "latency_ms": round(latency_ms, 2),
                },
            )

            if response.status_code in (404, 422):
                raise StoreValidationError(_detail(response), status_code=response.status_code)
            if response.status_code >= 400:
                raise StoreError(
                    f"{method} {path} -> {response.status_code}: {_detail(response)}",
                    status_code=response.status_code,
                )
            return response.json()

    # ---------------------------------------------------------------- reads

    def health(self) -> dict[str, Any]:
        return self.request("GET", "/health")

    def list_products(
        self, category: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        return self.request("GET", "/products", params=_params(category=category, status=status))

    def get_product(self, product_id: str) -> dict[str, Any]:
        return self.request("GET", f"/products/{product_id}")

    def list_metrics(
        self,
        product_id: str | None = None,
        category: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.request(
            "GET",
            "/metrics",
            params=_params(
                product_id=product_id,
                category=category,
                start_date=start_date,
                end_date=end_date,
            ),
        )

    def list_change_history(
        self, product_id: str | None = None, since: str | None = None
    ) -> list[dict[str, Any]]:
        return self.request(
            "GET", "/change-history", params=_params(product_id=product_id, since=since)
        )

    def list_restock_orders(
        self, product_id: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        return self.request(
            "GET", "/restock-orders", params=_params(product_id=product_id, status=status)
        )

    # --------------------------------------------------------------- writes

    def update_price(self, product_id: str, price: float, reason: str) -> dict[str, Any]:
        return self.request(
            "PATCH", f"/products/{product_id}/price", json={"price": price, "reason": reason}
        )

    def update_status(self, product_id: str, status: str, reason: str) -> dict[str, Any]:
        return self.request(
            "PATCH", f"/products/{product_id}/status", json={"status": status, "reason": reason}
        )

    def create_restock_order(self, product_id: str, quantity: int, reason: str) -> dict[str, Any]:
        return self.request(
            "POST",
            "/restock-orders",
            json={"product_id": product_id, "quantity": quantity, "reason": reason},
        )

    # ---------------------------------------------------------------- admin

    def admin_reset(self) -> dict[str, Any]:
        return self.request("POST", "/admin/reset")

    def admin_set_faults(self, **faults: Any) -> dict[str, Any]:
        return self.request("POST", "/admin/faults", json=faults)

    def admin_get_faults(self) -> dict[str, Any]:
        return self.request("GET", "/admin/faults")


def _params(**kwargs: Any) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if v is not None}


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:300]
    if isinstance(body, dict) and "detail" in body:
        return str(body["detail"])[:300]
    return str(body)[:300]
