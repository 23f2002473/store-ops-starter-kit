"""Error types shared by the store client, tools, and orchestrator."""

from __future__ import annotations


class AgentError(Exception):
    """Base class for agent errors."""


class StoreError(AgentError):
    """Any failure talking to the mock store API."""

    def __init__(self, message: str, *, status_code: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


class StoreValidationError(StoreError):
    """The store rejected the request (422/404). Never retried."""

    def __init__(self, message: str, *, status_code: int):
        super().__init__(message, status_code=status_code, retryable=False)


class RateLimitExhaustedError(StoreError):
    """429s continued past the retry budget."""


class ToolError(AgentError):
    """Unknown tool, bad arguments, or a tool that refused to run."""


class AnalysisError(AgentError):
    """The read-only SQL runner rejected or aborted a query."""
