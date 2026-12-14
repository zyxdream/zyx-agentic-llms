"""Model boundary. OpenAI, DeepSeek and SubQ Savant share the Responses API.

Only transport facts live here. Tool semantics, authorization, compaction and
publication stay application-owned, so a new provider needs no new harness.
"""
from dataclasses import dataclass
from typing import Protocol, Callable


@dataclass(frozen=True)
class ModelCapabilities:
    tools: bool = True
    structured_output: bool = True
    reasoning_continuation: bool = True


@dataclass(frozen=True)
class ModelDecision:
    checkpoint: dict
    tool_calls: list[dict]
    completion_prompt: dict | None = None


class ModelProvider(Protocol):
    capabilities: ModelCapabilities
    def request(self, *, model: str, effort: str, tools: list) -> dict: ...
    def decide(self, *, model: str, effort: str, tools: list, prepare_input: Callable,
               capture_completion_prompt: bool = False) -> ModelDecision: ...
    def structured(self, prompt, schema, **options): ...


def provider_for(model):
    """Resolve the transport provider from the model catalog."""
    from backend.ai import model_catalog
    return model_catalog.provider_for_model(model)


def base_url(provider):
    from backend.ai import model_catalog
    return model_catalog.PROVIDER_BASE_URLS.get(provider)


def api_key(provider):
    from backend.ai import model_catalog
    return model_catalog.api_key(provider)


def current_provider() -> ModelProvider:
    """Return the Responses adapter. Provider selection happens per model."""
    import os
    supported = {'openai', 'deepseek', 'subq'}
    configured = os.getenv('MODEL_PROVIDER', 'openai')
    if configured not in supported:
        raise ValueError('This release supports MODEL_PROVIDER=openai, deepseek or subq.')
    from .openai import OpenAIProvider
    return OpenAIProvider()
