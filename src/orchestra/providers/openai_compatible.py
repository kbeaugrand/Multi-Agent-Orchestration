"""OpenAI-compatible chat completions over urllib (no third-party client)."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

from .base import Completion, Provider, ProviderError


class OpenAICompatibleProvider(Provider):
    name = "openai"

    def __init__(self, *, base_url: str, api_key: str, timeout_s: float = 90.0, retries: int = 2) -> None:
        if not api_key:
            raise ProviderError("ORCH_API_KEY is required when ORCH_PROVIDER=openai")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout_s = timeout_s
        self.retries = retries

    def complete(
        self,
        *,
        tag: str,
        system: str,
        user: str,
        model: str | None = None,
        metadata: dict | None = None,
    ) -> Completion:
        payload = {
            "model": model or "gpt-4o-mini",
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        body = json.dumps(payload).encode("utf-8")
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            request = urllib.request.Request(
                f"{self.base_url}/chat/completions",
                data=body,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "orchestra-demo/0.1",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                    data = json.loads(response.read().decode("utf-8"))
                usage = data.get("usage", {})
                return Completion(
                    text=data["choices"][0]["message"]["content"],
                    model=data.get("model", model or ""),
                    tokens_in=int(usage.get("prompt_tokens", 0)),
                    tokens_out=int(usage.get("completion_tokens", 0)),
                )
            except (urllib.error.URLError, KeyError, json.JSONDecodeError) as exc:
                last_error = exc
                if attempt < self.retries:
                    time.sleep(1.5 * (attempt + 1))
        raise ProviderError(f"{tag}: provider call failed after {self.retries + 1} attempts: {last_error}")
