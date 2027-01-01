"""Model providers.

Three names, two implementations:

* ``mock``      - deterministic, offline, zero cost. It exercises the protocol, not
                  model quality: it is what makes the demo runnable in a container
                  with no network at all.
* ``lmstudio``  - a model served by LM Studio on the host, over the OpenAI-compatible
                  ``/chat/completions`` route. No key needed.
* ``openai``    - the same client pointed at any hosted OpenAI-compatible endpoint.

Both real providers are configured entirely from the environment (see config.py),
so the same image runs against a local model or a hosted one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .base import Completion, Provider, ProviderError, streamed
from .mock import MockProvider

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..config import Config

__all__ = ["Completion", "Provider", "ProviderError", "MockProvider", "build_provider", "streamed"]


def build_provider(config: Config) -> Provider:
    name = (config.provider or "mock").strip().lower()
    if name == "mock":
        return MockProvider()
    if name in {"openai", "lmstudio"}:
        from .openai_compatible import OpenAICompatibleProvider

        return OpenAICompatibleProvider(
            base_url=config.base_url,
            api_key=config.api_key,
            model_lead=config.model_lead,
            model_worker=config.model_worker,
            temperature=config.temperature,
            max_tokens=config.max_tokens,
            timeout_s=config.http_timeout_s,
            allowed_hosts=config.allowed_hosts,
            reasoning_by_tag={
                "plan": config.reasoning_lead,
                "curate": config.reasoning_lead,
                "verify": config.reasoning_verifier,
                "skill": config.reasoning_skill,
                "classify": config.reasoning_worker,
                "work": config.reasoning_worker,
            },
        )
    raise ProviderError(f"unknown provider: {name!r}")
