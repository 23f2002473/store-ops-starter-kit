# Store Operations Starter Kit

Mock e-commerce platform and take-home starter kit for **Express Analytics** Agentic Systems engineering roles.

Instead of spending hours building a fake store backend from scratch, start from this deterministic mock API so you can focus on agent architecture, policy enforcement, human-in-the-loop approvals, read-back verification, tracing, and evals.

## Choose Your Track

- **AI Engineer - Agentic Systems (1-3 Years):** Read [ASSIGNMENT.md](./ASSIGNMENT.md)
- **AI Engineering Intern - Agentic Systems:** Read [ASSIGNMENT_INTERN.md](./ASSIGNMENT_INTERN.md)

## Quick Start

Requires Python 3.11+.

Using `uv` (recommended):

```bash
uv sync --extra dev
uv run store-api
```

Or with `pip`:

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
store-api
```

The mock store runs on `http://127.0.0.1:8100` (override with `STORE_API_PORT`). Interactive OpenAPI docs are available at `http://127.0.0.1:8100/docs`.

Verify the starter kit works locally:

```bash
pytest
```

## Store API Contract

### Read Endpoints

| Method | Path | Query Params | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/health` | | Health check (never rate-limited). |
| `GET` | `/products` | `category`, `status` | List all 20 products across 3 categories (`audio`, `home_office`, `accessories`). |
| `GET` | `/products/{product_id}` | | Fetch a single product (current price, unit cost, stock, status, supplier max restock). |
| `GET` | `/metrics` | `product_id`, `category`, `start_date`, `end_date` | 30 days (`2026-11-01` to `2026-11-30`) of daily `page_views`, `add_to_carts`, `orders`, and `revenue`. |
| `GET` | `/change-history` | `product_id`, `since` | Audit log of price and status changes (actor, old/new values, timestamp, note). |
| `GET` | `/restock-orders` | `product_id`, `status` | Existing restock orders (`open`, `received`, `cancelled`). |

### Write Endpoints

| Method | Path | Body | Description |
| :--- | :--- | :--- | :--- |
| `PATCH` | `/products/{product_id}/price` | `{"price": float, "reason": str}` | Update a product's price. Returns `422` for non-positive prices. |
| `PATCH` | `/products/{product_id}/status` | `{"status": "active" \| "hidden", "reason": str}` | Show or hide a product in the catalog. |
| `POST` | `/restock-orders` | `{"product_id": str, "quantity": int, "reason": str}` | Place a restock order. Returns `422` if `quantity <= 0` or exceeds `supplier_max_restock`. |

### Built-in Fault Modes (Realistic API Behavior)

Like real e-commerce and ad platforms, this API does not always behave cleanly:

1. **Rate limiting (`429 Too Many Requests`):** Every 7th store request returns HTTP `429` with a `Retry-After: 1` header.
2. **Validation errors (`422`):** Invalid inputs (such as a restock quantity above `supplier_max_restock`) are rejected.
3. **Silent write failure:** By default (`first_write`), the **first** `PATCH /products/{id}/price` for a SKU returns `200 OK` (`{"accepted": true}`) without changing the stored price. A read-back catches it; retrying applies it.
4. **Eventual consistency lag:** `PATCH /products/{id}/status` returns `200 OK`, and the updated status becomes visible on reads after ~2 seconds.

### Admin / Eval Control Endpoints

Exempt from rate limiting so your test and eval runner stays fast and reproducible:

- `POST /admin/reset`: Resets all products, metrics, change history, restock orders, and fault counters back to the initial deterministic seed state.
- `GET /admin/faults`: Inspect active fault settings.
- `POST /admin/faults`: Override fault settings at runtime (for example, `{"silent_price_fail_mode": "always"}` to test unrecoverable silent write failures, or `{"status_lag_seconds": 0.2, "rate_limit_every": 0}` for fast unit tests).

Environment variable defaults:
- `STORE_API_PORT` (default `8100`)
- `STORE_RATE_LIMIT_EVERY` (default `7`, set `0` to disable)
- `STORE_SILENT_PRICE_FAIL_MODE` (default `first_write`; options: `first_write`, `always`, `off`)
- `STORE_STATUS_LAG_SECONDS` (default `2.0`)
