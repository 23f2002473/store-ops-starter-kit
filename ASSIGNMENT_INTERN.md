# Take-Home Assignment (Intern): Store Operations Agent

**Role:** AI Engineering Intern - Agentic Systems
**Starter Kit:** https://github.com/ExpressAnalytics/store-ops-starter-kit
**Expected Effort:** ~3-4 hours (take 2 days around your classes or schedule)
**Submission:** GitHub repository (public, or private with Express Analytics reviewers invited) + README
**Stack:** Python (FastAPI or CLI); any LLM provider (OpenAI, Anthropic, Gemini, Groq, etc.)

*Please read this entire document before starting.*

## Overview

Store managers monitor daily sales metrics, diagnose drops, and update prices, product visibility, and stock orders. A careless automated change can cost real money.

Your task is to build a small, reliable AI agent against the **pre-built Mock Store API included in this repository** (`store_api/`). Because the mock store is already built for you, focus on clean Python, grounded data analysis, safe writes, and tests.

**Note on AI coding tools:** You are welcome to use AI coding tools (Claude Code, Cursor, etc.). Keep your code small, clean, and easy to explain. In the follow-up call, we will walk through your code and a trace together and ask you to make a small live change.

## Scenario

A store manager asks:

> "Revenue is down about 20% recently even though traffic is roughly flat. Find out why and propose fixes."

The mock store (`store_api`) comes with 30 days of deterministic data across 20 products, planted issues, and realistic API quirks (rate limits, silent write failure on first price update, and propagation delay on status updates).

## Requirements

### 1. Investigate with Tools & Code (Not Guesswork)
- Build a clean agent loop (your own loop or LangGraph/LangChain) with typed read tools for the mock store (`/products`, `/metrics`, `/change-history`, `/restock-orders`).
- Compute metrics in code or SQL (for example, Python/pandas or DuckDB/SQLite over the fetched data) rather than asking the LLM to do arithmetic over raw JSON rows.
- Identify the root causes behind the revenue drop and any urgent operational risks, citing exact product IDs and verified numbers.

### 2. Safe Writes, Policy Check & Read-Back
- Add a deterministic **policy check in code** (not just in the prompt) before any write tool runs:
  - Block setting a price below `unit_cost`.
  - Block changing a price by more than 30% in one step.
  - Block discounting an out-of-stock product (`stock == 0`).
- Require explicit **human approval** (via a simple CLI prompt or FastAPI endpoint) before applying proposed changes.
- Handle HTTP `429 Too Many Requests` with retries/backoff.
- After applying a write, **read the product back** from the mock store to confirm it actually took effect:
  - Catch the mock store's silent price-update failure (retry once; report clearly if it still fails).
  - Account for the ~2 second delay on status updates before verifying.

### 3. Tracing & Automated Tests
- Save a structured trace for each run (JSON file or LangSmith/OpenTelemetry) showing tool calls, inputs/outputs, policy decisions, and token usage or latency.
- Write at least **3 automated deterministic tests/evals** runnable with one command (`pytest`), using `POST /admin/reset` and `POST /admin/faults`:
  1. Your policy layer blocks invalid writes (below unit cost, >30% change, out-of-stock discount).
  2. Your write + read-back logic catches the silent price write failure (and does not report success when `silent_price_fail_mode="always"`).
  3. Your diagnosis/analysis accurately flags the planted issues and matches the seed data numbers.

## Deliverables

1. A GitHub repository with your code and clear run instructions.
2. A short `README.md` with:
   - How to install and run your agent and tests.
   - One example run output (diagnosis, proposed changes, approval, read-back verification).
   - A brief note on your design choices and what you would improve with more time.

## What You Do NOT Need

- No frontend UI.
- No server-restart persistence or complex rollback engine.
- No multi-provider abstraction or OS-level container sandbox.

A small, clean solution that actually works and has passing tests will stand out far more than an over-engineered one.
