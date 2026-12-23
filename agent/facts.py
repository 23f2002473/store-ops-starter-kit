"""Grounding ledger.

Nothing the model writes is trusted as a number. Every figure that comes out of
a tool result, a SQL cell, or a deterministic calculation is registered here
with its source. The final narrative is then scanned: any number in the prose
that does not trace back to a registered fact is listed in the report as
ungrounded and flips `grounding.ok` to false.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# Tokens that carry digits but are identifiers or dates, not claims.
_MASK = re.compile(
    r"\b(?:SKU-\d+|CHG-\d+|RO-\d+|chg_[0-9a-f]+|run_[0-9a-f]+|evt_[0-9a-f]+|apr_[0-9a-f]+"
    r"|q\d{3}|\d{4}-\d{2}-\d{2}(?:T[\d:.]+Z?)?)\b"
)
# Ordered-list markers ("1. ", "2) ") are formatting, not figures. Models that
# write numbered findings would otherwise fail grounding on their own bullets.
_LIST_MARKER = re.compile(r"(?m)^[ \t]*\d{1,2}[.)](?=\s)")
# A leading word character means this is an identifier (catalog_import_v2), not a claim.
_NUMBER = re.compile(r"(?<![A-Za-z0-9_])[-+]?\$?\s?\d[\d,]*(?:\.\d+)?\s?%?")


@dataclass(frozen=True)
class Fact:
    value: float
    metric: str
    source: str
    query_id: str


class FactLedger:
    def __init__(self) -> None:
        self._facts: list[Fact] = []

    def __len__(self) -> int:
        return len(self._facts)

    def add(self, metric: str, value: Any, source: str, query_id: str = "") -> None:
        number = _as_float(value)
        if number is None:
            return
        self._facts.append(Fact(number, metric, source, query_id))

    def absorb_metrics(self, metrics: list[Any], prefix: str = "") -> None:
        """Register `diagnosis.Metric` objects, optionally namespaced by SKU."""
        for m in metrics:
            self.add(f"{prefix}{m.metric}" if prefix else m.metric, m.value, m.source, m.query_id)

    def absorb_query(self, result: Any) -> None:
        """Register every numeric cell of a query result as traceable."""
        for row in result.rows:
            for column, cell in zip(result.columns, row, strict=False):
                self.add(f"{result.query_id}.{column}", cell, "sql", result.query_id)

    def absorb_mapping(self, mapping: dict[str, Any], source: str) -> None:
        for key, value in mapping.items():
            self.add(key, value, source)

    def lookup(self, number: float) -> Fact | None:
        for fact in self._facts:
            if _close(number, fact.value) or _close(number, abs(fact.value)):
                return fact
        return None

    def scan(self, text: str) -> list[dict[str, Any]]:
        """Return the numbers in `text` that no registered fact supports."""
        masked = _LIST_MARKER.sub(" ", _MASK.sub(" ", text or ""))
        ungrounded: list[dict[str, Any]] = []
        for match in _NUMBER.finditer(masked):
            number = _as_float(match.group())
            if number is None or self.lookup(number) is not None:
                continue
            ungrounded.append({"text": match.group().strip(), "value": number})
        return ungrounded

    def sources(self) -> list[dict[str, Any]]:
        """Deduplicate on (metric, value) - the same metric name legitimately
        holds different values for different SKUs, and dropping those would
        make real numbers look ungrounded."""
        seen: dict[tuple[str, float], dict[str, Any]] = {}
        for fact in self._facts:
            key = (fact.metric, fact.value)
            if key not in seen:
                seen[key] = {
                    "metric": fact.metric,
                    "value": fact.value,
                    "source": fact.source,
                    "query_id": fact.query_id,
                }
        return list(seen.values())


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if not isinstance(value, str):
        return None
    cleaned = value.strip().replace(",", "").replace("$", "").replace("%", "").replace(" ", "")
    if not cleaned or cleaned in ("+", "-", "."):
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _close(candidate: float, fact: float) -> bool:
    return abs(candidate - fact) <= max(0.01, abs(fact) * 0.005)
