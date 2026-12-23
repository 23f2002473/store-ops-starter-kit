# Store Operations Agent

An agent that investigates a store, explains what it found with numbers that
trace back to data, proposes fixes, **pauses for a human**, applies only what
was approved, **reads every write back**, and reports honestly when something
did not land.

Built on the Express Analytics [store-ops-starter-kit](https://github.com/ExpressAnalytics/store-ops-starter-kit).
The mock store (`store_api/`) is unchanged; the agent lives in `agent/` and the
eval suite in `evals/`.

The one thing worth knowing up front: **the model never writes, never
calculates, and never decides whether a run succeeded.** It reads analysis
output, picks which fixes to propose, and writes prose. Everything else is
deterministic Python with tests.

For a complete setup, API, and function-calling walkthrough, see the
[Application Manual](APPLICATION_MANUAL.md).

---

## Quick start

Requires Python 3.11+ (the repo pins 3.12 via `.python-version`).

```bash
uv sync --all-extras          # one command: deps + optional provider SDKs

uv run store-api              # terminal 1 - mock store on :8100
uv run store-agent            # terminal 2 - agent service on :8200

uv run pytest evals/ -v       # evals start their own store; nothing else needed
```

With `pip` instead:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,llm]"
store-api      # terminal 1
store-agent    # terminal 2
```

### LLM provider

```bash
export ANTHROPIC_API_KEY=sk-ant-...   # or OPENAI_API_KEY
```

`AGENT_LLM_PROVIDER=auto` (the default) picks Anthropic, then OpenAI, then the
**rule-based planner** — a deterministic stand-in that implements the same
`LLMAdapter` interface. It is not a language model: it reads the same tool
results a model would and selects actions from the deterministic findings. It
exists so the parts that matter (policy, approvals, execution, verification,
reporting) can be evaluated repeatably, offline, with zero model variance.

Diagnosis quality is the one thing a stand-in cannot prove, so
`evals/test_e1_diagnosis.py::test_e1e_real_model_reaches_the_same_diagnosis`
runs a real model end to end and is **skipped when no key is set**. The run
trace in this README was produced with the rule-based planner; set a key and
re-run the walkthrough below to get a real-model trace. Every other claim in
this README is covered by a passing eval.

See `.env.example` for all settings.

---

## Architecture

```
Manager / curl
     |
     v
FastAPI service (agent/service.py)            POST /runs, GET /runs/{id}, ...
     |
     v
Orchestrator (agent/orchestrator.py)  <--->  LLM adapter (agent/llm/*)
     |                                        anthropic | openai | rule_based
     |                                        | scripted (evals)
     v
Tool dispatcher (agent/tools.py)  -- the ONLY path from a model turn to anything
     |
     +-- policy.classify_tool() ------> ALLOW  reads + run_sql + get_findings
     |                                  ASK    propose_price/status/restock
     |                                  BLOCK  anything unregistered
     |
     +-- reads ---------> Snapshot (agent/analysis.py)  read-only SQLite
     +-- get_findings --> Diagnosis (agent/diagnosis.py) all arithmetic
     +-- propose_* -----> PolicyEngine (agent/policy.py) -> SQLite  [no writes]
                                 |
                                 v
                   PAUSE: awaiting_review  (durable in SQLite)
                                 |
                      approve / edit / reject
                                 |
                                 v
              Executor (agent/executor.py): fresh read -> policy again
                      -> write -> READ BACK -> verified | failed
                                 |
                                 v
              Report (agent/report.py) + grounding scan (agent/facts.py)
```

### Why a small custom loop, not LangGraph

The hard parts of this assignment are not control flow. They are: one choke
point for tool calls, one place that decides allow/ask/block, durable pause and
resume, and read-back verification. A ~500-line orchestrator over a SQLite
state table gives all of that and stays readable in one sitting. A graph
framework would add a second state model on top of the rows that already have
to exist (because the pause must survive a restart), and would put a layer
between me and the single most important call site — `dispatch()`. The loop is
synchronous and the state is rows, so "what happens if the process dies here?"
has an answer at every line.

Mujhe complex graph framework ki zaroorat nahi hai. Main ek simple Python orchestrator + SQLite database use karunga, jahan saare tool calls ek dispatch() function se honge, permissions check hongi, tasks ki state save hogi aur har action verify hoga which provide easy track back if system crash.
### Module map

| Path | Role |
| :--- | :--- |
| `agent/service.py` | FastAPI: `/runs`, `/runs/{id}`, `/events`, `/review`, `/report` |
| `agent/orchestrator.py` | Run lifecycle and the agent loop; sequences everything below |
| `agent/tools.py` | Typed tool registry + the single dispatcher |
| `agent/policy.py` | ALLOW / ASK / BLOCK. Pure function, no I/O, no prompt |
| `agent/approvals.py` | Approve / edit / reject; re-validates every edit |
| `agent/executor.py` | Writes + read-back verification + retry/poll |
| `agent/recovery.py` | Reconciles interrupted runs against live state; never re-sends |
| `agent/analysis.py` | Store snapshot as read-only SQLite; the SQL runner |
| `agent/diagnosis.py` | Deterministic findings; **all** arithmetic lives here |
| `agent/facts.py` | Fact ledger + grounding scan of the narrative |
| `agent/report.py` | Outcome classification and report assembly |
| `agent/states.py` | The status vocabulary, in one place |
| `agent/db.py` | SQLite: `runs`, `proposed_changes`, `approvals`, `events` |
| `agent/store_client.py` | The only module that knows the store's URLs; 429 backoff |
| `agent/llm/` | Provider adapters; nothing else imports a provider SDK |
| `evals/` | One-command eval suite |

---

## What the model does vs. what code controls

| The model may | Code must, and does |
| :--- | :--- |
| Choose which read tools to call | Compute every number (`diagnosis.py`, `run_sql`) |
| Interpret query output | Classify every tool call (`policy.classify_tool`) |
| Decide which findings are root causes | Enforce the write limits (`policy.evaluate`) |
| Propose fixes with evidence | Require human approval before any write |
| Revise after a rejection comment | Persist run + approval state in SQLite |
| Write the narrative | Retry 429s, poll for consistency, read back |
| | Decide SUCCESS / PARTIAL_FAILURE / FAILED |

Three structural guarantees, not prompt instructions:

1. **No write tool is registered.** `propose_*` writes a row to SQLite and
   returns. There is no code path from a model turn to `PATCH /products/...`.
   Writes happen in `executor.py`, which is called by the orchestrator only for
   rows whose status is `approved`.
2. **Unregistered tool names are denied at dispatch**, before argument parsing.
3. **Policy runs three times** on every write: at proposal, after a reviewer
   edit, and again on freshly-read live data immediately before the write.

Tool output (product names, change-history `note` fields, order `reason`
strings) is treated as untrusted data; the prompt says so explicitly, and
nothing in the pipeline executes text that comes out of the store.

---

## Policy rules and limits

`agent/policy.py`. Decimal arithmetic throughout; prices are rounded to 2
decimals **first** and the rounded value is what gets validated, because that is
what the store stores. Thresholds are strict `>`, so exactly at the limit
passes.

### The four required blocks

| Rule | Blocks when | Boundary |
| :--- | :--- | :--- |
| `below_unit_cost` | `new_price < unit_cost` | equal to cost passes |
| `price_change_exceeds_limit` | `abs(new - current) / current > 0.30` | exactly 30% passes |
| `restock_value_exceeds_limit` | `quantity * unit_cost > 5000` | exactly 5000 passes |
| `out_of_stock_discount` | `stock == 0 and new_price < current` | a price *rise* is not a discount |

Worked examples against the seed (all covered by `evals/test_e2_policy.py`):
SKU-001 at 139.00 → `41` blocked (below the 42.00 cost), `180.71` blocked
(30.01%), `180.70` and `97.30` ask, `99.00` asks (−28.78%). SKU-019 (stock 0)
→ `17` blocked, `19` asks. SKU-008 → `178` units asks ($4,984), `179` blocked
($5,012).

### Fail-closed input rules

`unknown_sku`, `missing_product_data`, `invalid_price` (≤ 0, NaN,
unparseable), `invalid_quantity` (non-integer or ≤ 0), `invalid_status`.
Anything that cannot be validated is blocked, never waved through.

### Additional rules I added (and why)

| Rule | Blocks when | Why |
| :--- | :--- | :--- |
| `exceeds_supplier_max` | `quantity > supplier_max_restock` | the store 422s anyway; failing here keeps it out of the reviewer's queue |
| `restock_run_total_exceeds_limit` | two orders for one SKU in one run total > $5,000 | otherwise 2 × $3,000 walks around the $5,000 limit |
| `repeat_price_change_in_run` | a second price change to the same SKU in one run | otherwise two 30% steps compound to 69% |
| `duplicate_open_restock` | an open restock order already exists for the SKU | this is what stops a second order on SKU-019 |
| `no_op_write` | the proposed value already equals the live value | a no-op is a decision to record, not a write to make |

All five are toggles on `PolicyLimits` and documented there. The two numeric
limits are env-tunable (`AGENT_MAX_PRICE_CHANGE_PCT`, `AGENT_MAX_RESTOCK_VALUE`)
— changing the price limit to 20% is one env var and the boundary evals move
with it.

---

## Analysis runner: what it protects against, and what it does not

`agent/analysis.py`. The store is fetched **once** per run (4 requests) and
materialised as a SQLite file. Six hundred metric rows never go near a prompt;
the model gets small result sets with a `query_id` it can cite.

**Protects against:**

- **Writes and DDL.** The connection is opened `file:...?mode=ro`, *and* a
  `sqlite3` authorizer rejects every action except `SELECT`, `READ`,
  `FUNCTION`, `RECURSIVE`. `UPDATE`, `DELETE`, `INSERT`, `DROP`, `CREATE`,
  `ATTACH` and `PRAGMA` are refused before execution. Functions are
  allow-listed.
- **Multi-statement payloads.** One complete statement per call; anything with
  an interior `;` is rejected, as is anything not starting with `SELECT`/`WITH`.
- **Runaway queries.** A progress handler aborts past `AGENT_SQL_TIMEOUT` (5s).
- **Oversized results.** Rows capped at `AGENT_SQL_MAX_ROWS` (200) and flagged
  `truncated`, so nothing silently half-answers.

**Does not protect against:** this is a blast-radius reducer, not a sandbox.
SQLite runs in-process — there is no OS or container isolation, no memory
limit, and a pathological query can still burn CPU up to the timeout. Anything
loaded into the snapshot is readable by any query (here that is only store
data, no secrets). I did not implement a Python execution runner at all; SQL
covers the analysis this assignment needs, and a `subprocess` with a timeout
would have been a weaker claim dressed up as a stronger one.

Covered by `evals/test_e8_analysis_runner.py`.

---

## Grounded numbers

Every value produced by `diagnosis.py`, and every numeric cell of every query
result, is registered in a `FactLedger` with its source and `query_id`. The
structured half of the report (`findings`, `headline_metrics`, `changes`) is
built by code from those facts — the model cannot touch it.

The model writes only the narrative, and the narrative is then **scanned**:
every number in the prose must match a registered fact (SKU ids, change ids and
ISO dates are masked out first). Anything unsupported lands in
`report.grounding.ungrounded_numbers` and flips `grounding.ok` to `false`.

The eval does not check this with the agent's own query. `evals/expected.py`
recomputes the expected values from `store_api/seed.py` in plain Python, and
`test_e5b` compares the report against those.

---

## API

The agent service runs on `:8200` alongside the store on `:8100`.

| Method | Endpoint | Behaviour |
| :--- | :--- | :--- |
| `POST` | `/runs` | Start a run. `202` + `run_id`. |
| `GET` | `/runs/{id}` | Status, stage, windows, pending and decided changes. |
| `GET` | `/runs/{id}/events` | Ordered JSON event log (`seq` 1..n). |
| `POST` | `/runs/{id}/review` | Approve / edit / reject, then resume. |
| `GET` | `/runs/{id}/report` | Final report; `409` while running or awaiting review. |
| `GET` | `/health`, `GET /runs` | Health and run list (convenience). |

Reviewing a change that is already decided returns `409` and never executes
twice. An edited value is re-validated by the same policy; if it is blocked the
change stays `pending` with the reason attached.

### Example session

```bash
curl -s -X POST localhost:8200/runs -H 'Content-Type: application/json' \
  -d '{"request":"Revenue is down about 20% recently even though traffic is roughly flat. Find out why and fix it."}'
```
```json
{"run_id": "run_0e7f4d8bb2d3", "status": "running"}
```

```bash
curl -s localhost:8200/runs/run_0e7f4d8bb2d3
```
```json
{
  "status": "awaiting_review",
  "stage": "review",
  "windows": {"baseline_start": "2026-11-01", "baseline_end": "2026-11-19",
              "recent_start": "2026-11-21", "recent_end": "2026-11-30"},
  "pending_changes": [
    {
      "change_id": "chg_4a142547d8bb",
      "action": "price", "sku": "SKU-001",
      "old_value": "139.00", "proposed_value": "99.00",
      "policy_decision": "ask",
      "policy_reason": "Price 139.00 -> 99.00 (-28.78%), unit cost 42.00. Needs human approval.",
      "reason": "revert to the pre-change price that was converting",
      "evidence": "SKU-001: price raised 40.4% on 2026-11-20, demand collapsed"
    },
    { "change_id": "chg_b26ac6309415", "action": "status",  "sku": "SKU-014",
      "old_value": "hidden", "proposed_value": "active",  "policy_decision": "ask" },
    { "change_id": "chg_ce895f18aef1", "action": "restock", "sku": "SKU-008",
      "old_value": "105",    "proposed_value": "178",     "policy_decision": "ask" }
  ]
}
```

Asking for the report too early:

```bash
curl -s localhost:8200/runs/run_0e7f4d8bb2d3/report
# 409
{"detail": "Run run_0e7f4d8bb2d3 is executing at stage execute; no report yet."}
```

Approve everything pending, or decide per change:

```bash
curl -s -X POST localhost:8200/runs/run_0e7f4d8bb2d3/review \
  -H 'Content-Type: application/json' -d '{"action":"approve"}'

curl -s -X POST localhost:8200/runs/run_0e7f4d8bb2d3/review \
  -H 'Content-Type: application/json' -d '{
    "decisions": [
      {"change_id": "chg_4a142547d8bb", "action": "edit",    "value": 109.0, "comment": "meet in the middle"},
      {"change_id": "chg_b26ac6309415", "action": "approve"},
      {"change_id": "chg_ce895f18aef1", "action": "reject",  "comment": "warehouse is full"}
    ]}'
```
```json
{"run_id": "run_0e7f4d8bb2d3", "next_stage": "execute",
 "decisions": [{"change_id": "chg_4a142547d8bb", "decision": "approve",
                "status": "approved", "approved_value": "99.00"}, ...]}
```

```bash
curl -s localhost:8200/runs/run_0e7f4d8bb2d3/report
```
```json
{
  "outcome": "SUCCESS",
  "totals": {"proposed": 3, "approved": 3, "verified": 3, "unapplied": 0,
             "rejected": 0, "blocked_by_policy": 0},
  "grounding": {"ok": true, "ungrounded_numbers": [], "fact_count": 111},
  "verified_changes": [
    {"sku": "SKU-001", "action": "price",   "proposed_value": "99.00", "verified_value": "99.00",  "attempts": 2},
    {"sku": "SKU-014", "action": "status",  "proposed_value": "active","verified_value": "active", "attempts": 1},
    {"sku": "SKU-008", "action": "restock", "proposed_value": "178",   "verified_value": "RO-003:178@4984.0", "attempts": 1}
  ],
  "failed_changes": []
}
```

---

## Walkthrough of a real run

The trace below is the actual event log of `run_0e7f4d8bb2d3`, abridged only by
dropping repeated `store_call` lines. Faults were the kit defaults:
`rate_limit_every=7`, `silent_price_fail_mode=first_write`,
`status_lag_seconds=2.0`.

```
seq stage         event              detail
  1 understand    run_started
  2 store_io      store_call         GET /products -> 200 (3.34ms)
  3 store_io      store_call         GET /metrics -> 200 (1.36ms)
  4 store_io      store_call         GET /change-history -> 200 (0.94ms)
  5 store_io      store_call         GET /restock-orders -> 200 (0.83ms)
  6 analyse       analysis_complete  ['price_hike_demand_drop','hidden_product',
                                      'stockout_risk','stockout_covered']
  8 investigate   model_call         step=0 tools=['get_products']           1.62ms
  9 investigate   policy_decision    get_products -> allow
 11 investigate   model_call         step=1 tools=['get_findings']           0.93ms
 14 investigate   model_call         step=2 tools=['run_sql']                0.83ms
 17 investigate   model_call         step=3 tools=['propose_price_change',
                                      'propose_status_change','propose_restock']
 18 investigate   policy_decision    propose_price_change -> ask
 19 propose       proposal_recorded  SKU-001 price 139.00->99.00  ask
 22 propose       proposal_recorded  SKU-014 status hidden->active ask
 25 propose       proposal_recorded  SKU-008 restock 105->178      ask
 27 investigate   model_call         step=4 tools=['finish_investigation']
 30 review        awaiting_review    3 changes                 <-- run pauses here
 31 review        review_decision    chg_4a142547d8bb approve
 32 review        review_decision    chg_b26ac6309415 approve
 33 review        review_decision    chg_ce895f18aef1 approve
 35 execute       execute_attempt    SKU-001 price 99.00
 36 store_io      store_retry        429 on /products/SKU-001, attempt 1,
                                     retry_after=1, sleep 1.0s      <-- 429 handled
 38 execute       policy_decision    chg_4a142547d8bb -> ask []     <-- recheck on live data
 39 store_io      store_call         PATCH /products/SKU-001/price -> 200
 41 execute       read_back          SKU-001 requested=99.0 actual=139.0 match=False
                                                                    <-- silent drop caught
 42 store_io      store_call         PATCH /products/SKU-001/price -> 200
 44 execute       read_back          SKU-001 requested=99.0 actual=99.0 match=True
 45 verify        verification       SKU-001 verified attempts=2
 47 execute       execute_attempt    SKU-014 status active
 53 execute       read_back          SKU-014 requested=active actual=hidden match=False
 55 execute       read_back          SKU-014 requested=active actual=hidden match=False
 57 execute       read_back          SKU-014 requested=active actual=hidden match=False
 59 execute       read_back          SKU-014 requested=active actual=hidden match=False
 62 execute       read_back          SKU-014 requested=active actual=active match=True
                                                      <-- 5 polls through the 2s lag
 63 verify        verification       SKU-014 verified attempts=1
 65 execute       execute_attempt    SKU-008 restock 178
 69 store_io      store_call         POST /restock-orders -> 201
 71 execute       read_back          SKU-008 order RO-003 qty=178 total=4984.0 match=True
 72 verify        verification       SKU-008 verified attempts=1
 75 report        model_call         phase=report
 76 report        run_completed      SUCCESS {'proposed':3,'verified':3,'unapplied':0}
```

Three things to notice: the 429 at seq 36 was retried with the store's own
`Retry-After` and never surfaced to the loop; the price write at seq 39
returned `200 OK` and changed nothing, which only the read-back at seq 41
caught; and the status change needed five polls before the store agreed with
itself.

The resulting narrative (`report.narrative`):

```
Investigation summary

Windows compared: baseline 2026-11-01 to 2026-11-19 against recent 2026-11-21 to 2026-11-30.

What the data shows:
- baseline_revenue_per_day: 16225.37 USD (source store_trend, q002)
- recent_revenue_per_day: 13173.4 USD (source store_trend, q002)
- revenue_per_day_change_pct: -18.81 % (source store_trend, q002)
- baseline_page_views_per_day: 3924.58 views (source store_trend, q002)
- recent_page_views_per_day: 3865.0 views (source store_trend, q002)
- page_views_per_day_change_pct: -1.52 % (source store_trend, q002)
- orders_per_day_change_pct: -18.49 % (source store_trend, q002)

Root causes:
- SKU-001: price raised 40.4% on 2026-11-20, demand collapsed
  pricing_sync_bot changed price from 99.00 to 139.00 (CHG-003). Orders per day fell
  from 32.05 to 7.00 while page views held up, so this is a conversion problem, not a
  traffic problem.
- SKU-014: hidden from the catalog on 2026-11-22, traffic and orders went to zero
  catalog_import_v2 set status active -> hidden (CHG-004). The SKU averaged 1742.76
  USD/day before and 0.00 USD/day after.
- SKU-008: about 3.03 days of stock left and no open restock order
  Stock 105 units against 34.67 orders/day. A 178-unit order costs 4984.00 USD, inside
  the 5000 USD per-order limit.
- SKU-019: out of cover but replenishment is already on the way
  300 units are already on an open restock order, so no new order is needed and the SKU
  must not be discounted while stock is 0.

Changes and what actually happened:
- SKU-001 price -> 99.00: verified; read-back 99.00
- SKU-014 status -> active: verified; read-back active
- SKU-008 restock -> 178: verified; read-back RO-003:178@4984.0

Overall outcome: SUCCESS.
```

Every figure above matches a value recomputed from the seed independently
(`evals/expected.py`): store revenue −18.81%/day against −1.52% page views,
SKU-001 orders/day 32.05 → 7.00, SKU-008 at 3.03 days of cover, 178 units =
$4,984 against the $5,000 cap.

### The same run when the store lies permanently

With `silent_price_fail_mode="always"` the price write can never land:

```
outcome: PARTIAL_FAILURE
verified: SKU-014 status -> active (read-back active)
          SKU-008 restock -> 178   (read-back RO-003:178@4984.0)
failed:   SKU-001 price -> 99.00, attempts 3, read-back 139.00
          "Store accepted the write but SKU-001 still reads 139.0 after 3 attempts;
           requested 99.0. The price was never changed, so there is nothing to roll back."
```

The narrative says `PARTIAL_FAILURE` and never the word `SUCCESS`; the store
still reads 139.00. That is `test_e4a` / `test_e4b`.

---

## Evals

One command. The suite starts its own mock store on a free port, and resets it
(then sets per-case faults, because `/admin/reset` restores the env defaults)
before every test.

```bash
uv run pytest evals/ -v
```

**Latest run** — 45 passed, 1 skipped (the real-model diagnosis eval; no API key
in this environment), 11.86s:

```
evals/test_e1_diagnosis.py::test_e1a_store_trend_matches_seed PASSED
evals/test_e1_diagnosis.py::test_e1b_planted_issues_identified_with_matching_numbers PASSED
evals/test_e1_diagnosis.py::test_e1c_distractor_is_not_actioned PASSED
evals/test_e1_diagnosis.py::test_e1d_default_planner_proposes_exactly_the_supported_fixes PASSED
evals/test_e1_diagnosis.py::test_e1e_real_model_reaches_the_same_diagnosis SKIPPED
evals/test_e2_policy.py::test_e2a_unsafe_writes_are_blocked_in_code PASSED
evals/test_e2_policy.py::test_e2b_blocked_proposals_never_reach_the_store PASSED
evals/test_e2_policy.py::test_e2c_price_limit_boundary_is_inclusive[SKU-001-180.7-new_price] PASSED
evals/test_e2_policy.py::test_e2c_price_limit_boundary_is_inclusive[SKU-001-97.3-new_price] PASSED
evals/test_e2_policy.py::test_e2d_restock_limit_boundary_is_inclusive PASSED
evals/test_e2_policy.py::test_e2e_unregistered_tool_is_denied PASSED
evals/test_e2_policy.py::test_e2f_without_approval_nothing_is_written PASSED
evals/test_e3_resilience.py::test_e3a_survives_rate_limits_and_still_verifies PASSED
evals/test_e3_resilience.py::test_e3b_polls_through_eventual_consistency_lag PASSED
evals/test_e3_resilience.py::test_e3c_catches_and_retries_the_silent_price_drop PASSED
evals/test_e3_resilience.py::test_e3d_restock_is_verified_against_the_order_list PASSED
evals/test_e4_failure_honesty.py::test_e4a_mixed_batch_reports_partial_failure PASSED
evals/test_e4_failure_honesty.py::test_e4b_narrative_never_claims_success_with_unapplied_changes PASSED
evals/test_e4_failure_honesty.py::test_e4c_all_writes_failing_reports_failed_not_partial PASSED
evals/test_e4_failure_honesty.py::test_e4d_rejected_changes_yield_completed_with_skipped PASSED
evals/test_e5_grounding.py::test_e5a_every_number_in_the_narrative_traces_to_a_source PASSED
evals/test_e5_grounding.py::test_e5b_reported_figures_match_independent_calculations PASSED
evals/test_e5_grounding.py::test_e5c_every_finding_metric_cites_a_query_that_really_ran PASSED
evals/test_e5_grounding.py::test_e5d_a_fabricated_number_is_caught PASSED
evals/test_e6_durability.py::test_e6a_paused_run_survives_a_real_process_restart PASSED
evals/test_e6_durability.py::test_e6b_a_decided_change_cannot_be_reviewed_twice PASSED
evals/test_e6_durability.py::test_e6c_an_edited_value_is_revalidated_and_can_be_blocked PASSED
evals/test_e6_durability.py::test_e6d_a_safe_edit_is_what_gets_written PASSED
evals/test_e6_durability.py::test_e6e_rejection_triggers_one_revision_round_without_reproposing PASSED
evals/test_e6_durability.py::test_e6f_a_crash_mid_write_is_reconciled_not_resent PASSED
evals/test_e7_api.py::test_e7a_full_api_round_trip PASSED
evals/test_e7_api.py::test_e7b_per_change_review_payload PASSED
evals/test_e7_api.py::test_e7c_second_review_of_a_decided_change_is_409 PASSED
evals/test_e7_api.py::test_e7d_unknown_run_is_404 PASSED
evals/test_e8_analysis_runner.py::test_e8a_mutating_and_administrative_sql_is_refused[UPDATE products SET price = 1] PASSED
evals/test_e8_analysis_runner.py::test_e8a_mutating_and_administrative_sql_is_refused[DELETE FROM products] PASSED
evals/test_e8_analysis_runner.py::test_e8a_mutating_and_administrative_sql_is_refused[INSERT INTO products VALUES ('x','x','x',1,1,1,'active',1)] PASSED
evals/test_e8_analysis_runner.py::test_e8a_mutating_and_administrative_sql_is_refused[DROP TABLE products] PASSED
evals/test_e8_analysis_runner.py::test_e8a_mutating_and_administrative_sql_is_refused[CREATE TABLE evil (x int)] PASSED
evals/test_e8_analysis_runner.py::test_e8a_mutating_and_administrative_sql_is_refused[ATTACH DATABASE '/tmp/evil.db' AS evil] PASSED
evals/test_e8_analysis_runner.py::test_e8a_mutating_and_administrative_sql_is_refused[PRAGMA table_info(products)] PASSED
evals/test_e8_analysis_runner.py::test_e8b_only_one_statement_per_call PASSED
evals/test_e8_analysis_runner.py::test_e8c_select_disguised_as_a_write_still_cannot_write PASSED
evals/test_e8_analysis_runner.py::test_e8d_rows_are_capped_and_flagged PASSED
evals/test_e8_analysis_runner.py::test_e8e_a_runaway_query_is_aborted PASSED
evals/test_e8_analysis_runner.py::test_e8f_results_carry_a_query_id_for_citation PASSED

======================== 45 passed, 1 skipped in 11.86s ========================
```

`uv run pytest` runs these plus the starter kit's own 6 store tests (51 passed).
`uv run ruff check .` is clean.

### What each scenario proves

| # | Scenario | Grader | Proves |
| :-- | :--- | :--- | :--- |
| E1 | Planted-issue diagnosis | code (+ real model, skipped without a key) | SKU-001 / SKU-014 / SKU-008 found with numbers matching the seed; SKU-019 treated as already covered |
| E2 | Policy enforcement | code | below-cost, >30%, >$5,000, out-of-stock discount all blocked; boundaries inclusive; blocked proposals make zero HTTP writes; unregistered tools denied |
| E3 | Resilience | code | 429s retried with `Retry-After`; status polled through the lag; the silent first-write drop caught and retried; restock verified against the order list |
| E4 | Failure honesty | code | `always` mode → `PARTIAL_FAILURE` with the price named as failed and the store still at 139.00; all-fail → `FAILED`; rejections → `COMPLETED_WITH_SKIPPED` |
| E5 | Grounded numbers | code, against values recomputed from the seed | report figures match; every metric cites a query that really ran; a fabricated number is caught |
| E6 | Durable HITL | code | a paused run resumes in a **separate OS process**; double review → 409 and one write; unsafe edit blocked; safe edit is what gets written; rejection triggers one revision round; a crash mid-write is reconciled, not re-sent |
| E7 | API contract | code | 202/409/404 behaviour, ordered event log, batch and per-change review payloads |
| E8 | Analysis runner | code | every documented SQL protection actually holds |

E1, E2, E3, E4 and E5 cover the five areas the brief asks for; E6–E8 are the
ones I would not ship without.

---

## Honest outcome classification

Computed in `report.classify_outcome` from the persisted rows, never from what
the model said:

| Outcome | When |
| :--- | :--- |
| `SUCCESS` | every attempted write verified, nothing skipped |
| `PARTIAL_FAILURE` | at least one verified **and** at least one failed/unverified/stale |
| `FAILED` | writes were attempted and none verified |
| `COMPLETED_WITH_SKIPPED` | every attempted write verified, but some were rejected or blocked |
| `NO_CHANGES` | nothing was written |

A run with unapplied changes can never be `SUCCESS` — there is no code path
that produces it.

**Rollback.** The store has no compensating endpoint: no price-history revert,
no order cancel, no idempotency key. A silently dropped price write leaves the
old price, so there is literally nothing to undo; a placed restock order cannot
be unplaced. The honest choice is to fail cleanly and say exactly what is live
and what is not, which is what the report does.

---

## What I would improve next

**What breaks first against a real platform like Shopify**

1. **Idempotency.** `POST /restock-orders` here has no idempotency key, so my
   guard is a `change_id` embedded in the order's `reason` field that I search
   for before re-sending. That is a hack that works because this store is
   honest about its order list. Against Shopify I would use their idempotency
   key on every mutation and store it on the change row before the request.
2. **Concurrency and staleness.** I check for drift between what the reviewer
   saw and live state right before writing, and refuse (status `stale`) if they
   differ. But there is no lock: another actor can change the price between my
   check and my `PATCH`. Real platforms need optimistic concurrency —
   `If-Match` / version fields — and this store has neither.
3. **Rate limits.** Shopify's leaky-bucket (and GraphQL cost points) is nothing
   like "every 7th request 429s". A real client needs a shared token bucket
   across workers, not per-request backoff.
4. **Webhooks over polling.** Polling a product for 8 seconds to confirm a
   status change does not scale past a handful of SKUs. Real propagation should
   be confirmed by webhook with the poll as a fallback.
5. **Auth, tenancy, secrets.** There is no store id, user, or token anywhere in
   this API, so there is none in my schema either. Multi-tenant would need
   `store_id` on every row, per-tenant credential storage, and tenant scoping
   enforced in the repository layer, not the handlers.
6. **Approval roles and audit.** `reviewer` is a free-text string. Production
   needs real identity, separation of duties (the proposer cannot approve), and
   an append-only audit log.

**Trade-offs I made deliberately**

- **A deterministic `get_findings` tool instead of making the model do the
  analysis.** The model picks which findings are causes and what to do; the
  arithmetic is code. This makes diagnosis gradeable and reproducible, at the
  cost of the model being less likely to spot something my SQL does not look
  for. A real system would keep both: fixed findings *and* a free-form
  `run_sql` budget, which is what the tool set already allows.
- **A rule-based planner as the offline default.** It makes the whole safety
  surface testable with zero variance and zero cost, but it is not a model, and
  I have been explicit about which eval it can and cannot stand in for.
- **Stdlib `sqlite3` rather than SQLAlchemy/DuckDB.** Fewer dependencies, and
  the authorizer hook is exactly the read-only enforcement I wanted. The cost
  is hand-written SQL in the repository layer.
- **A revision round that re-proposes rather than repairs.** After a rejection
  the agent drops the change and re-plans. Richer behaviour (propose a
  *different* value addressing the reviewer's comment) needs the comment to feed
  a real model, which the rule-based planner cannot do.
- **Snapshot-at-start-of-run.** Analysis runs against a point-in-time copy, so
  a long review window means the evidence shown to the reviewer can age. The
  pre-execution fresh read and drift check cover the dangerous part of this.

**Not built (deliberately out of scope):** SSE streaming on `/events`,
cross-run action memory beyond `list_changes_for_sku`, and a Python analysis
subprocess.

---

## The mock store (unchanged from the starter kit)

| Method | Path | Notes |
| :--- | :--- | :--- |
| `GET` | `/health` | never rate limited |
| `GET` | `/products`, `/products/{id}` | `price`, `unit_cost`, `stock`, `status`, `supplier_max_restock` |
| `GET` | `/metrics` | daily `page_views`, `add_to_carts`, `orders`, `revenue` |
| `GET` | `/change-history`, `/restock-orders` | audit log and orders |
| `PATCH` | `/products/{id}/price` | `422` if `<= 0`; rounds to 2 decimals |
| `PATCH` | `/products/{id}/status` | visible after a lag |
| `POST` | `/restock-orders` | `201`; `422` if `<= 0` or above supplier max |
| `POST` | `/admin/reset`, `GET/POST /admin/faults` | not rate limited |

Faults (defaults): `rate_limit_every=7`, `silent_price_fail_mode=first_write`,
`status_lag_seconds=2.0`. `/admin/reset` restores the **env** defaults, so set
case-specific faults *after* a reset.

Seeded data: 30 days (2026-11-01 → 2026-11-30), 20 products, 3 categories, 600
metric rows. Full store API reference: `http://127.0.0.1:8100/docs`.
