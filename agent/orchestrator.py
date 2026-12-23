"""Run lifecycle: investigate, pause for review, execute, verify, report.

The loop is deliberately small and synchronous. State lives in SQLite, not in
Python objects, so a paused run is just rows: the process can die between any
two steps and `advance()` picks the run up from where the database says it is.

Review handling lives in `agent.approvals`, crash reconciliation in
`agent.recovery`, and every write limit in `agent.policy`. This module only
sequences them.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from agent.analysis import Snapshot, build_snapshot
from agent.approvals import ApprovalManager, ReviewError
from agent.clock import REAL_CLOCK, Clock
from agent.config import Settings
from agent.db import Database
from agent.diagnosis import Diagnosis, diagnose
from agent.executor import Executor
from agent.facts import FactLedger
from agent.llm.base import LLMAdapter, LLMResponse, tool_result_message
from agent.llm.factory import build_llm
from agent.llm.rule_based import REPORT_MARKER, REVISION_MARKER, RuleBasedPlanner
from agent.policy import PolicyEngine, PolicyResult, RunContext, WriteIntent
from agent.prompts import INVESTIGATION_SYSTEM, REPORT_SYSTEM
from agent.recovery import recover_interrupted_runs
from agent.report import build_payload, classify_outcome, finalize
from agent.states import (
    APPROVED,
    AWAITING_REVIEW,
    BLOCKED,
    BLOCKED_AT_EXECUTION,
    COMPLETED,
    EXECUTING,
    PENDING,
    REJECTED,
    RUNNING,
)
from agent.store_client import StoreClient
from agent.tools import ToolContext, dispatch, tool_specs

__all__ = ["Orchestrator", "ReviewError", "Session"]


@dataclass
class Session:
    """Per-advance working set. The snapshot is built lazily, because the
    execute path does not need one."""

    settings: Settings
    client: StoreClient
    policy: PolicyEngine
    ledger: FactLedger
    _snapshot: Snapshot | None = None
    _diagnosis: Diagnosis | None = None

    @property
    def snapshot(self) -> Snapshot:
        if self._snapshot is None:
            self._snapshot = build_snapshot(self.client)
        return self._snapshot

    @property
    def diagnosis(self) -> Diagnosis:
        if self._diagnosis is None:
            self._diagnosis = diagnose(self.snapshot, self.settings.policy)
        return self._diagnosis

    def close(self) -> None:
        self.client.close()


class Orchestrator:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        llm: LLMAdapter | None = None,
        clock: Clock = REAL_CLOCK,
    ) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        self.llm = llm or build_llm(settings)
        self.policy = PolicyEngine(settings.policy)
        self.approvals = ApprovalManager(db, self.policy)

    # ---------------------------------------------------------------- entry

    def start_run(self, request: str) -> str:
        run_id = self.db.create_run(request)
        self.db.append_event(
            run_id,
            "run_started",
            {"request": request, "model": self.llm.describe, "store": self.settings.store_base_url},
            stage="understand",
        )
        return run_id

    def advance(self, run_id: str) -> None:
        """Drive the run forward until it pauses for review or finishes."""
        run = self.db.get_run(run_id)
        if run is None or run["status"] in (COMPLETED, "failed"):
            return
        session = self._session(run_id)
        try:
            if run["stage"] in ("understand", "investigate", "revise"):
                self._investigate(run, session)
            if self._pause_for_review(run_id):
                return
            self._execute_approved(run_id, session)
            self._write_report(run_id, session)
        except Exception as exc:  # noqa: BLE001 - a run must never die silently
            self.db.append_event(run_id, "error", {"error": repr(exc)}, stage="error")
            self.db.update_run(run_id, status="failed", error=repr(exc))
        finally:
            session.close()

    def recover(self) -> list[str]:
        """Reconcile runs that were mid-flight when the process stopped."""
        return recover_interrupted_runs(self.db, self._session_client, self.llm.describe)

    # -------------------------------------------------------------- session

    def _session_client(self, run_id: str) -> StoreClient:
        return StoreClient(
            self.settings,
            trace=lambda t, p: self.db.append_event(run_id, t, p, stage="store_io"),
            clock=self.clock,
        )

    def _session(self, run_id: str) -> Session:
        return Session(
            settings=self.settings,
            client=self._session_client(run_id),
            policy=self.policy,
            ledger=FactLedger(),
        )

    def _seed_ledger(self, session: Session, run: dict[str, Any]) -> None:
        """Restore the fact ledger from persisted run context, plus the limits
        the report is allowed to quote."""
        for fact in (run.get("context") or {}).get("facts", []):
            session.ledger.add(
                fact["metric"], fact["value"], fact["source"], fact.get("query_id", "")
            )
        limits = self.settings.policy
        session.ledger.absorb_mapping(
            {
                "max_price_change_pct": float(limits.max_price_change_pct * 100),
                "max_restock_order_value": float(limits.max_restock_order_value),
            },
            "policy_limits",
        )

    def _run_context(self, session: Session) -> RunContext:
        """Cross-change state the policy needs: what is already on order."""
        open_units: dict[str, int] = {}
        try:
            for order in session.client.list_restock_orders(status="open"):
                open_units[order["product_id"]] = open_units.get(order["product_id"], 0) + int(
                    order["quantity"]
                )
        except Exception:  # noqa: BLE001 - absent evidence must not relax a limit
            open_units = {}
        return RunContext(open_restock_units_by_sku=open_units)

    # -------------------------------------------------------- investigation

    def _investigate(self, run: dict[str, Any], session: Session) -> None:
        run_id = run["run_id"]
        self.db.update_run(run_id, status=RUNNING, stage="investigate")
        self._prepare_analysis(run, session)

        ctx = self._tool_context(run_id, session)
        messages: list[dict[str, Any]] = list(run.get("messages") or [])
        messages.append({"role": "user", "content": [{"type": "text", "text": self._opening(run)}]})

        for step in range(self.settings.max_steps):
            response = self._model_turn(run_id, INVESTIGATION_SYSTEM, messages, step)
            messages.append(response.to_assistant_message())
            if not response.tool_calls:
                break
            messages.append(self._run_tools(run_id, response, ctx, session))
            self.db.update_run(run_id, messages=messages)
            if ctx.finished:
                break

        self._persist_context(run_id, run, session, ctx, messages)

    def _prepare_analysis(self, run: dict[str, Any], session: Session) -> None:
        diagnosis = session.diagnosis
        session.ledger.absorb_metrics(diagnosis.store_metrics)
        for finding in diagnosis.findings:
            session.ledger.absorb_metrics(finding.metrics, prefix=f"{finding.sku}.")
        # Window lengths are quotable figures too ("the last 10 days").
        session.ledger.absorb_mapping(
            {
                "baseline_days": diagnosis.windows.baseline_days,
                "recent_days": diagnosis.windows.recent_days,
            },
            "windows",
        )
        self._seed_ledger(session, run)
        self.db.append_event(
            run["run_id"],
            "analysis_complete",
            {
                "windows": diagnosis.windows.to_dict(),
                "finding_kinds": [f.kind for f in diagnosis.findings],
                "snapshot_counts": session.snapshot.counts,
            },
            stage="analyse",
        )

    def _run_tools(
        self, run_id: str, response: LLMResponse, ctx: ToolContext, session: Session
    ) -> dict[str, Any]:
        results = []
        for call in response.tool_calls:
            result = dispatch(call, ctx, session.policy)
            self.db.append_event(
                run_id,
                "tool_call",
                {
                    "tool": call.name,
                    "inputs": call.arguments,
                    "policy": result.decision,
                    "ok": result.ok,
                    "outputs": result.payload,
                },
                stage="investigate",
            )
            results.append((call.id, result.to_json()))
        return tool_result_message(results)

    def _opening(self, run: dict[str, Any]) -> str:
        rejected = [
            {"action": c["action"], "sku": c["sku"], "comment": self._rejection_comment(c)}
            for c in self.db.list_changes(run["run_id"])
            if c["status"] == REJECTED
        ]
        if not rejected:
            return (
                f"Store manager request: {run['request']}\n\n"
                "Investigate and propose fixes. Start with get_findings."
            )
        return (
            f"{REVISION_MARKER} The reviewer rejected some proposals. Revise the plan: do not "
            f"propose these again, and say in your summary that they were dropped.\n"
            f"{json.dumps({'rejected': rejected})}"
        )

    def _rejection_comment(self, change: dict[str, Any]) -> str:
        comments = [
            a["comment"]
            for a in self.db.list_approvals(change["run_id"])
            if a["change_id"] == change["change_id"] and a["decision"] == "reject"
        ]
        return comments[-1] if comments else ""

    def _tool_context(self, run_id: str, session: Session) -> ToolContext:
        return ToolContext(
            settings=self.settings,
            snapshot=session.snapshot,
            diagnosis=session.diagnosis,
            policy=session.policy,
            run_context=self._run_context(session),
            ledger=session.ledger,
            record_change=lambda **kwargs: self._record_change(run_id, **kwargs),
            trace=lambda t, p: self.db.append_event(run_id, t, p, stage="investigate"),
        )

    def _record_change(self, run_id: str, policy: PolicyResult, **fields: Any) -> str:
        """Persist one proposed change before the reviewer ever sees it."""
        change_id = self.db.insert_change(
            run_id,
            policy_decision=policy.decision,
            policy_rules=policy.rules,
            policy_reason=policy.reason,
            status=BLOCKED if policy.blocked else PENDING,
            **fields,
        )
        self.db.append_event(
            run_id,
            "proposal_recorded",
            {"change_id": change_id, "policy": policy.to_dict(), **fields},
            stage="propose",
        )
        return change_id

    def _model_turn(
        self, run_id: str, system: str, messages: list[dict[str, Any]], step: int
    ) -> LLMResponse:
        started = self.clock.monotonic()
        response = self.llm.complete(system, messages, tool_specs())
        self.db.append_event(
            run_id,
            "model_call",
            {
                "step": step,
                "provider": self.llm.provider,
                "model": self.llm.model,
                "text": response.text,
                "tool_calls": [
                    {"name": c.name, "arguments": c.arguments} for c in response.tool_calls
                ],
                "stop_reason": response.stop_reason,
            },
            stage="investigate",
            latency_ms=round((self.clock.monotonic() - started) * 1000, 2),
            tokens_in=response.tokens_in,
            tokens_out=response.tokens_out,
        )
        return response

    def _persist_context(
        self,
        run_id: str,
        run: dict[str, Any],
        session: Session,
        ctx: ToolContext,
        messages: list[dict[str, Any]],
    ) -> None:
        context = dict(run.get("context") or {})
        diagnosis = session.diagnosis.to_dict()
        context |= {
            "windows": diagnosis["windows"],
            "store_metrics": diagnosis["store_metrics"],
            "findings": diagnosis["findings"],
            "finish_summary": ctx.finish_summary or context.get("finish_summary", ""),
            "facts": session.ledger.sources(),
            "queries": {
                qid: {"sql": q.sql, "purpose": q.purpose, "row_count": q.row_count}
                for qid, q in session.snapshot.queries.items()
            },
            "llm": self.llm.describe,
            "snapshot_counts": session.snapshot.counts,
        }
        self.db.update_run(run_id, messages=messages, context=context)

    # --------------------------------------------------------------- review

    def _pause_for_review(self, run_id: str) -> bool:
        pending = [c for c in self.db.list_changes(run_id) if c["status"] == PENDING]
        if not pending:
            return False
        self.db.update_run(run_id, status=AWAITING_REVIEW, stage="review")
        self.db.append_event(
            run_id,
            "awaiting_review",
            {
                "pending": [
                    {
                        "change_id": c["change_id"],
                        "action": c["action"],
                        "sku": c["sku"],
                        "old_value": c["old_value"],
                        "proposed_value": c["proposed_value"],
                        "reason": c["reason"],
                        "evidence": c["evidence"],
                        "policy_reason": c["policy_reason"],
                    }
                    for c in pending
                ]
            },
            stage="review",
        )
        return True

    def review(self, run_id: str, decisions: list[dict[str, Any]]) -> dict[str, Any]:
        """Record reviewer decisions and queue the run for its next step."""
        run = self.db.get_run(run_id)
        if run is None:
            raise ReviewError(f"No run {run_id}", status_code=404)
        if run["status"] != AWAITING_REVIEW:
            raise ReviewError(f"Run {run_id} is {run['status']}, not awaiting review.")

        session = self._session(run_id)
        try:
            results = self.approvals.review(
                run_id, decisions, session.client, self._run_context(session)
            )
        finally:
            session.close()

        rejected = any(r["decision"] == "reject" for r in results)
        can_revise = int(run["round"]) < self.settings.max_revise_rounds
        next_stage = "revise" if rejected and can_revise else "execute"
        self.db.update_run(
            run_id,
            status=RUNNING,
            stage=next_stage,
            round=int(run["round"]) + (1 if next_stage == "revise" else 0),
        )
        return {"run_id": run_id, "decisions": results, "next_stage": next_stage}

    # ------------------------------------------------------------ execution

    def _execute_approved(self, run_id: str, session: Session) -> None:
        approved = [c for c in self.db.list_changes(run_id) if c["status"] == APPROVED]
        if not approved:
            return
        self.db.update_run(run_id, status=EXECUTING, stage="execute")
        executor = Executor(
            session.client,
            session.policy,
            self.settings,
            trace=lambda t, p: self.db.append_event(run_id, t, p, stage="execute"),
            clock=self.clock,
        )
        run_context = self._run_context(session)
        for change in approved:
            self._execute_one(run_id, change, executor, run_context, session)

    def _execute_one(
        self,
        run_id: str,
        change: dict[str, Any],
        executor: Executor,
        run_context: RunContext,
        session: Session,
    ) -> None:
        # Persist the intent before the write, so a crash here is reconcilable.
        self.db.update_change(change["change_id"], status=EXECUTING)
        self.db.append_event(
            run_id,
            "execute_attempt",
            {
                "change_id": change["change_id"],
                "action": change["action"],
                "sku": change["sku"],
                "value": change["approved_value"],
            },
            stage="execute",
        )
        outcome = executor.execute(change, run_context)
        status = BLOCKED_AT_EXECUTION if outcome.status == BLOCKED else outcome.status
        self.db.update_change(
            change["change_id"],
            status=status,
            attempts=outcome.attempts,
            verified_value=outcome.verified_value,
            error=outcome.error,
        )
        self.db.append_event(
            run_id,
            "verification",
            {
                "change_id": change["change_id"],
                "sku": change["sku"],
                "action": change["action"],
                "result": status,
                "attempts": outcome.attempts,
                "verified_value": outcome.verified_value,
                "error": outcome.error,
                **outcome.detail,
            },
            stage="verify",
        )
        if outcome.succeeded:
            applied = change["approved_value"] or change["proposed_value"]
            run_context.record(
                WriteIntent(change["action"], change["sku"], applied),
                _unit_cost(session, change["sku"]),
            )

    # --------------------------------------------------------------- report

    def _write_report(self, run_id: str, session: Session) -> None:
        run = self.db.get_run(run_id)
        if run is None:
            return
        self._seed_ledger(session, run)
        changes = self.db.list_changes(run_id)
        for change in changes:
            session.ledger.add(
                f"{change['sku']}.attempts", change["attempts"], "execution"
            )
        self.db.update_run(run_id, stage="report")
        outcome = classify_outcome(changes)
        payload = build_payload(run, changes, outcome)
        narrative = self._narrative(run_id, payload)
        ungrounded = session.ledger.scan(narrative)
        if ungrounded:
            self.db.append_event(
                run_id,
                "report_grounding_fallback",
                {"ungrounded_numbers": ungrounded},
                stage="report",
            )
            narrative = RuleBasedPlanner().complete(
                REPORT_SYSTEM, [self._report_message(payload)], None
            ).text
            if fallback_numbers := session.ledger.scan(narrative):
                raise RuntimeError(
                    f"Deterministic report contains ungrounded numbers: {fallback_numbers}"
                )
        report = finalize(run, changes, narrative, session.ledger, self.llm.describe)
        self.db.update_run(
            run_id, status=COMPLETED, stage="report", outcome=outcome, report=report
        )
        self.db.append_event(
            run_id,
            "run_completed",
            {"outcome": outcome, "totals": report["totals"], "grounding": report["grounding"]},
            stage="report",
        )

    def _narrative(self, run_id: str, payload: dict[str, Any]) -> str:
        message = self._report_message(payload)
        started = self.clock.monotonic()
        response = self.llm.complete(REPORT_SYSTEM, [message], None)
        self.db.append_event(
            run_id,
            "model_call",
            {"phase": "report", "provider": self.llm.provider, "model": self.llm.model},
            stage="report",
            latency_ms=round((self.clock.monotonic() - started) * 1000, 2),
            tokens_in=response.tokens_in,
            tokens_out=response.tokens_out,
        )
        return response.text

    @staticmethod
    def _report_message(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "role": "user",
            "content": [
                {"type": "text", "text": f"{REPORT_MARKER}\n{json.dumps(payload, default=str)}"}
            ],
        }


def _unit_cost(session: Session, sku: str) -> Decimal | None:
    try:
        return Decimal(str(session.client.get_product(sku)["unit_cost"]))
    except Exception:  # noqa: BLE001 - only used to tighten a limit, never to relax one
        return None
