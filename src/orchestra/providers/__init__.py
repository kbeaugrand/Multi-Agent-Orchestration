"""Model providers.

Two implementations ship with the demo:

* ``mock``   - deterministic, offline, zero cost. It exercises the protocol, not
               model quality: it is what makes the demo runnable in a network-less
               container.
* ``openai`` - any OpenAI-compatible ``/chat/completions`` endpoint, called with
               the standard library only.
"""

from __future__ import annotations

import os

from .base import Completion, Provider, ProviderError
from .mock import MockProvider

__all__ = ["Completion", "Provider", "ProviderError", "MockProvider", "build_provider"]


def build_provider(name: str) -> Provider:
    name = (name or "mock").strip().lower()
    if name == "mock":
        return MockProvider()
    if name == "openai":
        from .openai_compatible import OpenAICompatibleProvider

        return OpenAICompatibleProvider(
            base_url=os.environ.get("ORCH_BASE_URL", "https://api.openai.com/v1"),
            api_key=os.environ.get("ORCH_API_KEY", ""),
            timeout_s=float(os.environ.get("ORCH_HTTP_TIMEOUT_S", "90")),
        )
    raise ProviderError(f"unknown provider: {name!r}")
