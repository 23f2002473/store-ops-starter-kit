# Take-Home Assignment: Store Operations Agent

**Role:** AI Engineer - Agentic Systems (1-3 Years)
**Starter Kit:** https://github.com/ExpressAnalytics/store-ops-starter-kit
**Expected Effort:** ~6-8 hours (take 2-3 days around your schedule)
**Submission:** GitHub repository (public, or private with Express Analytics reviewers invited) + README
**Stack:** Python, FastAPI; your own lightweight agent loop or LangGraph

*Please read this entire document before starting.*

## Overview

Store managers run online stores by investigating sales metrics, diagnosing issues, and changing live prices, catalog visibility, and inventory orders. Mistakes cost real money.

Your task is to build an agent that investigates a store and safely applies fixes against the **pre-built Mock Store API included in this repository** (`store_api/`). Because the store API is already built for you, spend your time on the parts that matter:

- Every number the agent reports comes from data, never model memory.
- Every write goes through a deterministic policy hook and human approval.
- After every write, the agent reads back state to confirm the change actually took effect.
- Failures are surfaced honestly and never reported as success.

> This assignment tests how you design an agent that acts on real systems: what you put in deterministic code vs. what you leave to the model, how you keep the core harness clean and composable, how you handle lying/flaky APIs, and how you prove it works with evals.

**Note on AI coding tools:** You are welcome to use AI coding tools (Claude Code, Cursor, Codex, etc.); we use them daily too. Optimize for clean, minimal code that you fully understand. In the 30-minute follow-up call, we will walk through your code and a live trace together and ask you to make a small change or debug a new failure mode live.

## Scenario

A store manager sends a request such as:

> "Revenue is down about 20% recently even though traffic is roughly flat. Find out why and fix it."

The mock store (`store_api`) comes pre-seeded with 30 days of deterministic data across 3 categories and 20 products, including planted operational issues and realistic API faults (HTTP 429 rate limits, validation errors, silent price write failures, and eventual consistency lag on status changes).

Your agent should investigate the store, explain what it found with verified numbers, propose concrete fixes, pause for human review, apply approved changes safely, verify each change via read-back, and produce an honest final report.

## Requirements

### 1. Agent Architecture & Data Analysis

Design the agent cleanly: a thin custom loop with tools, a minimal orchestrator, or LangGraph. Prefer a small, composable core over sprawling boilerplate, and explain your design choices in the README.

1. **Clean tool & model boundary:** Register read and write tools for the mock store in one place with typed input schemas. Keep your LLM provider wiring cleanly isolated from the core loop and policy logic. (Use any LLM provider and any model, including cheap/small models; we judge the system, not the model.)
2. **Code/SQL-backed analysis:** Do not dump 600 raw metric rows into the prompt and ask the LLM to do mental math. Give the agent a way to run **read-only SQL** (e.g., DuckDB or SQLite over fetched store data) or a **timed Python analysis subprocess** with explicit limits. In your README, state what your analysis runner does and does not protect against.
3. **Grounded numbers:** Every figure in the final report must trace back to tool results or query outputs, not model guesses. Show in code or evals how you verify this.

### 2. Policy Hook, Approvals, Verification & Rollback

**This section carries the most weight.**

1. **Unified deterministic policy layer (in code, not the prompt):** Intercept every tool call at dispatch and classify it into one of three decisions:
   - **Allow:** All read and analysis calls.
   - **Ask (human approval):** All write calls.
   - **Block (deny):** Unsafe writes, enforced in code regardless of what the model asks for. At minimum, block:
     - setting a price below the product's `unit_cost`
     - changing a price by more than 30% in a single step
     - placing a restock order totaling more than $5,000
     - discounting a product that is currently out of stock
     Document your exact rules and limits in the README.
2. **Durable human-in-the-loop (HITL):** Before executing any write, the run pauses and exposes the proposed changes along with the evidence and reasoning behind each one. The reviewer can:
   - **Approve** the proposed changes (individually or as a batch),
   - **Edit** a value before approving (re-validated against your policy rules), or
   - **Reject with a comment**, causing the agent to revise its plan.
   Paused run state must survive a server restart (e.g., SQLite or PostgreSQL).
3. **Read-back verification & API resilience:**
   - Retry transient `429 Too Many Requests` responses with backoff.
   - After every write, read the object back from the mock store and compare it against what was requested.
   - Handle **eventual consistency** on status updates (polling briefly before declaring failure) and catch the **silent price write failure** (retry once or twice; if it still does not match, fail cleanly or roll back).
4. **Honest partial-failure reporting:** If 1 of 3 approved writes fails (for example, when `silent_price_fail_mode="always"` or a validation error occurs), the final report must state exactly which changes succeeded (with verified read-back values) and which failed. A run with unapplied changes must never report overall success.

### 3. Observability & Evals

1. **Tracing:** Record every run's steps: model calls, tool calls with inputs/outputs, policy decisions (`allow`/`ask`/`block`), approval decisions, latency, and token usage. LangSmith, OpenTelemetry, or structured JSON trace logs stored per run are all acceptable.
2. **One-command eval suite:** Build at least **5 eval scenarios** runnable with a single command (using `POST /admin/reset` and `POST /admin/faults` between cases for reproducibility). At least **3 must use deterministic code graders**, not an LLM judge. Cover:
   - Diagnosing the planted store issues accurately (with SKU IDs and numbers matching the seed data).
   - Policy enforcement (blocking a below-cost price, >30% jump, or discounting an out-of-stock product like `SKU-019`).
   - Resilience & failure honesty: succeeding through `429`s, eventual consistency lag, and `first_write` silent drop, **and** refusing to report success when `silent_price_fail_mode="always"`.
   - Grounded numbers: verifying reported figures match calculations over the seed data.
3. Include your latest eval output in the README.

### 4. API Requirements

Expose your agent through a FastAPI service (running alongside `store_api`):

| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| `POST` | `/runs` | Start a run from a natural-language request. Returns a `run_id`. |
| `GET` | `/runs/{id}` | Current run status, stage, and pending/decided proposed changes. |
| `GET` | `/runs/{id}/events` | Ordered event log of run steps (JSON list is required; SSE streaming is optional). |
| `POST` | `/runs/{id}/review` | Approve, edit, or reject (with a comment) proposed changes and resume the run. |
| `GET` | `/runs/{id}/report` | Final report once the run finishes (return `409` if still running or awaiting review). |

No frontend UI is required.

## Deliverables

1. A GitHub repository containing your agent code (either forked from this repo or referencing `store_api/` directly) with a clean, one-command setup.
2. A `README.md` covering:
   - Architecture overview and why you chose it (especially what lives in deterministic code vs. the model).
   - Setup, run instructions, and example `curl` requests/responses.
   - Policy limits and what your analysis runner/sandbox does and does not protect against.
   - Latest eval results and the command to reproduce them.
   - A walkthrough of one real run trace from start to finish (text/markdown in the README is great; a short Loom/video under 5 minutes is optional).
   - A brief "What I'd improve next" section: what would break first against a real platform like Shopify, and key trade-offs you made.

## Priority Order (If Short on Time)

A small, honest, well-tested system scores much higher than a sprawling one with hidden bugs. Prioritize in this order:

1. Deterministic policy hook + durable HITL + read-back verification
2. Evals + structured traces
3. Code/SQL analysis + grounded numbers
4. Optional polish (SSE streaming, multi-provider switching, extra tools)
