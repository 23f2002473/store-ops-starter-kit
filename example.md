# Store Operations Agent Example Run

This walkthrough records one complete run using the offline `rule_based` planner.
The run ID in this example is `run_393db6cb8b07`.

## 1. Prepare the environment

Activate the virtual environment:

```bash
cd <project-root>
source .venv/bin/activate
```

The Mock Store API was already running on port `8100`.

Verify it and reset the seeded data:

```bash
curl http://127.0.0.1:8100/health
curl -s -X POST http://127.0.0.1:8100/admin/reset
```

Expected response:

```json
{"status":"ok"}
{"status":"reset"}
```

## 2. Start and verify the Agent API

In another terminal, start the agent with the offline planner:

```bash
cd <project-root>
source .venv/bin/activate
export AGENT_LLM_PROVIDER=rule_based
uv run store-agent
```

Verify the agent:

```bash
curl http://127.0.0.1:8200/health
```

Response:

```json
{
  "status": "ok",
  "store": "http://127.0.0.1:8100",
  "model": {
    "provider": "rule_based",
    "model": "deterministic-planner-v1"
  },
  "db": "agent_runs.db"
}
```

## 3. Start the investigation

```bash
curl -s -X POST http://127.0.0.1:8200/runs \
  -H 'Content-Type: application/json' \
  -d '{"request":"Revenue is down about 20% recently even though traffic is roughly flat. Find out why and fix it."}'
```

Response:

```json
{"run_id":"run_393db6cb8b07","status":"running"}
```

## 4. Inspect the pending review

```bash
curl -s http://127.0.0.1:8200/runs/run_393db6cb8b07
```

The run reached:

```text
status: awaiting_review
stage: review
```

Three changes were proposed:

| Change ID | SKU | Action | Proposed value | Policy result |
| --- | --- | --- | --- | --- |
| `chg_2d641633b796` | `SKU-001` | Price | `99.00` | Human approval required |
| `chg_aea8929c85a3` | `SKU-014` | Status | `active` | Human approval required |
| `chg_04bcd7a2a980` | `SKU-008` | Restock | `178` units | Human approval required |

The restock proposal was for 178 units at `$4,984.00`, within the `$5,000.00`
per-order limit.

## 5. Approve the proposals

Approve all pending changes:

```bash
curl -s -X POST http://127.0.0.1:8200/runs/run_393db6cb8b07/review \
  -H 'Content-Type: application/json' \
  -d '{"action":"approve"}'
```

The response approved all three changes and set the next stage to `execute`.

## 6. Confirm execution

Poll the run:

```bash
curl -s http://127.0.0.1:8200/runs/run_393db6cb8b07
```

Final run state:

```text
status: completed
stage: report
outcome: SUCCESS
pending_changes: []
approved: 3
verified: 3
unapplied: 0
rejected: 0
```

Every approved change was verified by read-back:

| SKU | Change | Verified read-back |
| --- | --- | --- |
| `SKU-001` | Price changed to `99.00` | `99.00` |
| `SKU-014` | Status changed to `active` | `active` |
| `SKU-008` | Restocked `178` units | `RO-003:178@4984.0` |

## 7. Retrieve the final report

```bash
curl -s http://127.0.0.1:8200/runs/run_393db6cb8b07/report
```

The report returned `outcome: "SUCCESS"` and included these headline findings:

- Revenue per day fell from `16225.37` to `13173.4`, a change of `-18.81%`.
- Page views fell only from `3924.58` to `3865.0`, a change of `-1.52%`.
- Orders per day fell `18.49%`.

### Root causes

- `SKU-001`: A price increase from `99.00` to `139.00` on `2026-11-20`
  coincided with demand collapsing. Orders per day fell from `32.05` to `7.00`.
- `SKU-014`: The catalog status changed to `hidden` on `2026-11-22`.
  Revenue per day fell from `1742.76` to `0.00`.
- `SKU-008`: Stock was `105` units against average sales of `34.67` units per
  day, leaving about `3.03` days of cover.
- `SKU-019`: No new replenishment was proposed because `300` units were already
  on an open restock order and the SKU was out of stock.

### Verified report totals

```json
{
  "proposed": 3,
  "approved": 3,
  "verified": 3,
  "unapplied": 0,
  "rejected": 0,
  "blocked_by_policy": 0
}
```

The report grounding check returned `ok: true` with no ungrounded numbers.

## 8. Inspect the event trace

```bash
curl -s http://127.0.0.1:8200/runs/run_393db6cb8b07/events
```

This endpoint returns the ordered run event log with model calls, tool calls,
policy decisions, approval decisions, execution attempts, and report events.
