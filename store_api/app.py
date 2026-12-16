from __future__ import annotations

import os
import threading
import time
from datetime import UTC, datetime
from typing import Annotated

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from store_api.faults import FaultState
from store_api.models import (
    ChangeEvent,
    CreateRestockRequest,
    DailyMetric,
    FaultConfig,
    FaultConfigUpdate,
    PriceUpdateRequest,
    PriceUpdateResponse,
    Product,
    ProductStatus,
    RestockOrder,
    RestockStatus,
    StatusUpdateRequest,
    StatusUpdateResponse,
)
from store_api.seed import (
    build_seed_change_history,
    build_seed_metrics,
    build_seed_products,
    build_seed_restock_orders,
)


class StoreBackend:
    """In-memory deterministic e-commerce backend with realistic failure modes."""

    def __init__(self, fault_config: FaultConfig | None = None) -> None:
        self._lock = threading.Lock()
        self.faults = FaultState(config=fault_config or FaultConfig())
        self.products: dict[str, Product] = {}
        self.metrics: list[DailyMetric] = []
        self.change_history: list[ChangeEvent] = []
        self.restock_orders: list[RestockOrder] = []
        self.reset(fault_config=fault_config)

    def reset(self, fault_config: FaultConfig | None = None) -> None:
        with self._lock:
            self.products = build_seed_products()
            self.metrics = build_seed_metrics()
            self.change_history = build_seed_change_history()
            self.restock_orders = build_seed_restock_orders()
            self.faults.reset(config=fault_config)

    def _apply_ready_status_changes(self) -> None:
        ready = self.faults.pop_ready_status_changes(now=time.monotonic())
        for change in ready:
            product = self.products.get(change.product_id)
            if product is None:
                continue
            old_status = product.status
            if old_status == change.new_status:
                continue
            self.products[change.product_id] = product.model_copy(
                update={"status": change.new_status}
            )
            self.change_history.append(
                ChangeEvent(
                    id=f"CHG-{len(self.change_history) + 1:03d}",
                    timestamp=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    product_id=change.product_id,
                    actor="store_ops_agent",
                    field="status",
                    old_value=old_status,
                    new_value=change.new_status,
                    note=change.reason,
                )
            )

    def list_products(
        self,
        category: str | None = None,
        status: ProductStatus | None = None,
    ) -> list[Product]:
        with self._lock:
            self._apply_ready_status_changes()
            items = list(self.products.values())
            if category is not None:
                items = [p for p in items if p.category == category]
            if status is not None:
                items = [p for p in items if p.status == status]
            return [p.model_copy() for p in items]

    def get_product(self, product_id: str) -> Product:
        with self._lock:
            self._apply_ready_status_changes()
            product = self.products.get(product_id)
            if product is None:
                raise HTTPException(status_code=404, detail=f"Product '{product_id}' not found.")
            return product.model_copy()

    def list_metrics(
        self,
        product_id: str | None = None,
        category: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[DailyMetric]:
        with self._lock:
            if product_id is not None and product_id not in self.products:
                raise HTTPException(status_code=404, detail=f"Product '{product_id}' not found.")
            allowed_ids: set[str] | None = None
            if category is not None:
                allowed_ids = {p.id for p in self.products.values() if p.category == category}

            rows = self.metrics
            if product_id is not None:
                rows = [m for m in rows if m.product_id == product_id]
            if allowed_ids is not None:
                rows = [m for m in rows if m.product_id in allowed_ids]
            if start_date is not None:
                rows = [m for m in rows if m.date >= start_date]
            if end_date is not None:
                rows = [m for m in rows if m.date <= end_date]
            return rows

    def list_change_history(
        self,
        product_id: str | None = None,
        since: str | None = None,
    ) -> list[ChangeEvent]:
        with self._lock:
            self._apply_ready_status_changes()
            events = list(self.change_history)
            if product_id is not None:
                events = [e for e in events if e.product_id == product_id]
            if since is not None:
                events = [e for e in events if e.timestamp >= since]
            return events

    def list_restock_orders(
        self,
        product_id: str | None = None,
        status: RestockStatus | None = None,
    ) -> list[RestockOrder]:
        with self._lock:
            orders = list(self.restock_orders)
            if product_id is not None:
                orders = [o for o in orders if o.product_id == product_id]
            if status is not None:
                orders = [o for o in orders if o.status == status]
            return orders

    def update_price(self, product_id: str, body: PriceUpdateRequest) -> PriceUpdateResponse:
        with self._lock:
            product = self.products.get(product_id)
            if product is None:
                raise HTTPException(status_code=404, detail=f"Product '{product_id}' not found.")
            if body.price <= 0:
                raise HTTPException(
                    status_code=422,
                    detail="Price must be greater than 0.",
                )

            requested = round(body.price, 2)
            # Simulated silent write failure: returns 200 OK without applying the mutation.
            if self.faults.should_silently_drop_price(product_id):
                return PriceUpdateResponse(
                    accepted=True,
                    product_id=product_id,
                    requested_price=requested,
                    message="Price update accepted.",
                )

            old_price = product.price
            self.products[product_id] = product.model_copy(update={"price": requested})
            self.change_history.append(
                ChangeEvent(
                    id=f"CHG-{len(self.change_history) + 1:03d}",
                    timestamp=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    product_id=product_id,
                    actor="store_ops_agent",
                    field="price",
                    old_value=f"{old_price:.2f}",
                    new_value=f"{requested:.2f}",
                    note=body.reason,
                )
            )
            return PriceUpdateResponse(
                accepted=True,
                product_id=product_id,
                requested_price=requested,
                message="Price update accepted.",
            )

    def update_status(self, product_id: str, body: StatusUpdateRequest) -> StatusUpdateResponse:
        with self._lock:
            self._apply_ready_status_changes()
            product = self.products.get(product_id)
            if product is None:
                raise HTTPException(status_code=404, detail=f"Product '{product_id}' not found.")

            if self.faults.config.status_lag_seconds == 0:
                old_status = product.status
                self.products[product_id] = product.model_copy(update={"status": body.status})
                if old_status != body.status:
                    self.change_history.append(
                        ChangeEvent(
                            id=f"CHG-{len(self.change_history) + 1:03d}",
                            timestamp=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            product_id=product_id,
                            actor="store_ops_agent",
                            field="status",
                            old_value=old_status,
                            new_value=body.status,
                            note=body.reason,
                        )
                    )
            else:
                self.faults.schedule_status_change(
                    product_id=product_id,
                    new_status=body.status,
                    reason=body.reason,
                )

            return StatusUpdateResponse(
                accepted=True,
                product_id=product_id,
                requested_status=body.status,
                message="Status update queued for catalog propagation.",
            )

    def create_restock_order(self, body: CreateRestockRequest) -> RestockOrder:
        with self._lock:
            product = self.products.get(body.product_id)
            if product is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Product '{body.product_id}' not found.",
                )
            if body.quantity <= 0:
                raise HTTPException(
                    status_code=422,
                    detail="Restock quantity must be a positive integer.",
                )
            if body.quantity > product.supplier_max_restock:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"Quantity {body.quantity} exceeds supplier maximum of "
                        f"{product.supplier_max_restock} for {product.id}."
                    ),
                )

            order = RestockOrder(
                id=f"RO-{len(self.restock_orders) + 1:03d}",
                product_id=product.id,
                quantity=body.quantity,
                unit_cost=product.unit_cost,
                total_cost=round(body.quantity * product.unit_cost, 2),
                status="open",
                created_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                reason=body.reason,
            )
            self.restock_orders.append(order)
            return order


def _default_fault_config_from_env() -> FaultConfig:
    rate_limit = int(os.environ.get("STORE_RATE_LIMIT_EVERY", "7"))
    silent_mode = os.environ.get("STORE_SILENT_PRICE_FAIL_MODE", "first_write")
    status_lag = float(os.environ.get("STORE_STATUS_LAG_SECONDS", "2.0"))
    return FaultConfig(
        rate_limit_every=rate_limit,
        silent_price_fail_mode=silent_mode,  # type: ignore[arg-type]
        status_lag_seconds=status_lag,
    )


def create_app(fault_config: FaultConfig | None = None) -> FastAPI:
    backend = StoreBackend(fault_config=fault_config or _default_fault_config_from_env())
    app = FastAPI(
        title="Express Analytics Mock Store Platform",
        version="0.1.0",
        description="Deterministic e-commerce mock API with realistic failure modes.",
    )
    app.state.backend = backend

    @app.middleware("http")
    async def rate_limit_middleware(request: Request, call_next):
        path = request.url.path
        exempt = (
            path == "/health"
            or path.startswith("/admin")
            or path in ("/docs", "/openapi.json", "/redoc")
        )
        if not exempt and backend.faults.should_rate_limit():
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded. Retry with backoff."},
                headers={"Retry-After": "1"},
            )
        return await call_next(request)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/products", response_model=list[Product])
    def list_products(
        category: Annotated[str | None, Query()] = None,
        status: Annotated[ProductStatus | None, Query()] = None,
    ) -> list[Product]:
        return backend.list_products(category=category, status=status)

    @app.get("/products/{product_id}", response_model=Product)
    def get_product(product_id: str) -> Product:
        return backend.get_product(product_id)

    @app.get("/metrics", response_model=list[DailyMetric])
    def list_metrics(
        product_id: Annotated[str | None, Query()] = None,
        category: Annotated[str | None, Query()] = None,
        start_date: Annotated[
            str | None, Query(description="Inclusive ISO date YYYY-MM-DD")
        ] = None,
        end_date: Annotated[str | None, Query(description="Inclusive ISO date YYYY-MM-DD")] = None,
    ) -> list[DailyMetric]:
        return backend.list_metrics(
            product_id=product_id,
            category=category,
            start_date=start_date,
            end_date=end_date,
        )

    @app.get("/change-history", response_model=list[ChangeEvent])
    def list_change_history(
        product_id: Annotated[str | None, Query()] = None,
        since: Annotated[str | None, Query(description="Inclusive ISO timestamp prefix")] = None,
    ) -> list[ChangeEvent]:
        return backend.list_change_history(product_id=product_id, since=since)

    @app.get("/restock-orders", response_model=list[RestockOrder])
    def list_restock_orders(
        product_id: Annotated[str | None, Query()] = None,
        status: Annotated[RestockStatus | None, Query()] = None,
    ) -> list[RestockOrder]:
        return backend.list_restock_orders(product_id=product_id, status=status)

    @app.patch("/products/{product_id}/price", response_model=PriceUpdateResponse)
    def update_price(product_id: str, body: PriceUpdateRequest) -> PriceUpdateResponse:
        return backend.update_price(product_id, body)

    @app.patch("/products/{product_id}/status", response_model=StatusUpdateResponse)
    def update_status(product_id: str, body: StatusUpdateRequest) -> StatusUpdateResponse:
        return backend.update_status(product_id, body)

    @app.post("/restock-orders", response_model=RestockOrder, status_code=201)
    def create_restock_order(body: CreateRestockRequest) -> RestockOrder:
        return backend.create_restock_order(body)

    @app.post("/admin/reset")
    def admin_reset() -> dict[str, str]:
        backend.reset(fault_config=_default_fault_config_from_env())
        return {"status": "reset"}

    @app.get("/admin/faults", response_model=FaultConfig)
    def get_faults() -> FaultConfig:
        return backend.faults.config

    @app.post("/admin/faults", response_model=FaultConfig)
    def set_faults(body: FaultConfigUpdate) -> FaultConfig:
        return backend.faults.update_config(body)

    return app


app = create_app()


def run() -> None:
    port = int(os.environ.get("STORE_API_PORT", "8100"))
    uvicorn.run("store_api.app:app", host="127.0.0.1", port=port, reload=False)


if __name__ == "__main__":
    run()
