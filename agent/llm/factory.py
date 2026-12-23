"""Pick an LLM adapter from settings and environment, with no key required.

`auto` resolves in order: Anthropic key, OpenAI key, a reachable local Ollama,
then the deterministic rule-based planner.
"""

from __future__ import annotations

import os

import httpx

from agent.config import Settings
from agent.llm.base import LLMAdapter
from agent.llm.rule_based import RuleBasedPlanner


def resolve_provider(settings: Settings) -> str:
    provider = (settings.llm_provider or "auto").lower()
    if provider != "auto":
        return provider
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.environ.get("OPENAI_API_KEY"):
        return "openai"
    if _ollama_is_up(settings.ollama_host):
        return "ollama"
    return "rule_based"


def build_llm(settings: Settings) -> LLMAdapter:
    provider = resolve_provider(settings)

    if provider == "anthropic":
        from agent.llm.anthropic_adapter import AnthropicAdapter

        return AnthropicAdapter(model=settings.llm_model, max_tokens=settings.llm_max_tokens)
    if provider == "openai":
        from agent.llm.openai_adapter import OpenAIAdapter

        return OpenAIAdapter(model=settings.llm_model, max_tokens=settings.llm_max_tokens)
    if provider == "ollama":
        from agent.llm.ollama_adapter import OllamaAdapter

        return OllamaAdapter(
            model=settings.llm_model,
            max_tokens=settings.llm_max_tokens,
            host=settings.ollama_host,
            num_ctx=settings.ollama_num_ctx,
            think=settings.ollama_think,
        )
    if provider in ("rule_based", "none", "offline"):
        return RuleBasedPlanner()
    raise ValueError(f"Unknown AGENT_LLM_PROVIDER={provider!r}")


def _ollama_is_up(host: str) -> bool:
    """Cheap probe. Never let a local-model check stall service startup."""
    try:
        return httpx.get(f"{host.rstrip('/')}/api/tags", timeout=0.5).status_code == 200
    except Exception:  # noqa: BLE001 - absence is the answer
        return False
