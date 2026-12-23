"""Change and run status vocabulary, in one place.

A change moves: pending -> approved | rejected | blocked
                approved -> executing -> verified | failed | unverified
                                       | stale | blocked_at_execution
"""

from __future__ import annotations

# Proposal and review
PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
BLOCKED = "blocked"

# Execution and verification
EXECUTING = "executing"
VERIFIED = "verified"
FAILED = "failed"
UNVERIFIED = "unverified"
STALE = "stale"
BLOCKED_AT_EXECUTION = "blocked_at_execution"

#: Statuses that mean a write was actually attempted against the store.
ATTEMPTED = frozenset({VERIFIED, FAILED, UNVERIFIED, STALE, BLOCKED_AT_EXECUTION})
#: Statuses that mean a proposal never became a write.
SKIPPED = frozenset({REJECTED, BLOCKED, PENDING})

# Run status
RUNNING = "running"
AWAITING_REVIEW = "awaiting_review"
COMPLETED = "completed"
RUN_FAILED = "failed"
