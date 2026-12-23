"""Runtime settings for the Store Operations Agent.

Everything tunable lives here so the follow-up-call question "move the price
limit to 20%" is a one-line change (or an env var), not a code hunt.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal


def _env_str(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)))


def _env_float(name: str, default: float) -> float:
    return float(os.environ.get(name, str(default)))


def _env_decimal(name: str, default: str) -> Decimal:
    return Decimal(os.environ.get(name, default))


@dataclass(frozen=True)
class PolicyLimits:
    """Deterministic write limits. Enforced in code, never in the prompt."""

    max_price_change_pct: Decimal = field(
        default_factory=lambda: _env_decimal("AGENT_MAX_PRICE_CHANGE_PCT", "0.30")
    )
    max_restock_order_value: Decimal = field(
        default_factory=lambda: _env_decimal("AGENT_MAX_RESTOCK_VALUE", "5000")
    )
    # [ADD] rules beyond the four required ones; see README "Policy rules".
    block_split_restock_orders: bool = True
    block_repeat_price_change: bool = True
    block_duplicate_restock: bool = True
    block_no_op_writes: bool = True


@dataclass(frozen=True)
class Settings:
    store_base_url: str = field(
        default_factory=lambda: _env_str("STORE_API_URL", "http://127.0.0.1:8100")
    )
    db_path: str = field(default_factory=lambda: _env_str("AGENT_DB_PATH", "agent_runs.db"))

    # LLM wiring. "auto" picks anthropic -> openai -> rule_based by available keys.
    llm_provider: str = field(default_factory=lambda: _env_str("AGENT_LLM_PROVIDER", "auto"))
    llm_model: str = field(default_factory=lambda: _env_str("AGENT_LLM_MODEL", ""))
    llm_max_tokens: int = field(default_factory=lambda: _env_int("AGENT_LLM_MAX_TOKENS", 4096))

    # Local models via Ollama. num_ctx matters: the default Ollama context is
    # too small for this tool loop and overflow is silent.
    ollama_host: str = field(
        default_factory=lambda: _env_str("OLLAMA_HOST", "http://127.0.0.1:11434")
    )
    ollama_num_ctx: int = field(default_factory=lambda: _env_int("AGENT_OLLAMA_NUM_CTX", 32768))
    ollama_think: bool = field(
        default_factory=lambda: _env_str("AGENT_OLLAMA_THINK", "0") == "1"
    )

    # Agent loop bounds.
    max_steps: int = field(default_factory=lambda: _env_int("AGENT_MAX_STEPS", 24))
    max_revise_rounds: int = field(default_factory=lambda: _env_int("AGENT_MAX_REVISE_ROUNDS", 2))

    # Store client resilience.
    http_timeout_s: float = field(default_factory=lambda: _env_float("AGENT_HTTP_TIMEOUT", 10.0))
    max_429_retries: int = field(default_factory=lambda: _env_int("AGENT_MAX_429_RETRIES", 5))
    backoff_base_s: float = field(default_factory=lambda: _env_float("AGENT_BACKOFF_BASE", 1.0))
    backoff_cap_s: float = field(default_factory=lambda: _env_float("AGENT_BACKOFF_CAP", 4.0))

    # Verification.
    price_write_attempts: int = field(default_factory=lambda: _env_int("AGENT_PRICE_ATTEMPTS", 3))
    status_poll_deadline_s: float = field(
        default_factory=lambda: _env_float("AGENT_STATUS_POLL_DEADLINE", 8.0)
    )
    status_poll_interval_s: float = field(
        default_factory=lambda: _env_float("AGENT_STATUS_POLL_INTERVAL", 0.5)
    )

    # Analysis runner limits.
    sql_timeout_s: float = field(default_factory=lambda: _env_float("AGENT_SQL_TIMEOUT", 5.0))
    sql_max_rows: int = field(default_factory=lambda: _env_int("AGENT_SQL_MAX_ROWS", 200))

    policy: PolicyLimits = field(default_factory=PolicyLimits)


def load_settings() -> Settings:
    return Settings()
