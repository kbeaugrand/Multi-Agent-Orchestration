"""OpenAI-compatible chat completions over urllib (no third-party client).

Works against LM Studio (``http://host.docker.internal:1234/v1``) and against any
hosted endpoint that implements ``POST {base_url}/chat/completions``.

Two deliberate choices:

* the base URL host must be in an allowlist (``ORCH_ALLOWED_HOSTS``, defaulting to
  the base URL's own host). The application never builds a URL from agent output,
  so this is a second lock on the only outbound route the container has;
* no ``response_format`` is sent: local servers support it unevenly, so the caller
  extracts JSON tolerantly instead (see ``orchestra.jsonio``).
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

from .base import Completion, Provider, ProviderError


class OpenAICompatibleProvider(Provider):
    name = "openai"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        model_lead: str = "",
        model_worker: str = "",
        temperature: float = 0.0,
        max_tokens: int = 4096,
        timeout_s: float = 180.0,
        retries: int = 2,
        allowed_hosts: tuple[str, ...] = (),
        reasoning_by_tag: dict[str, str] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        host = (urlparse(self.base_url).hostname or "").lower()
        if not host:
            raise ProviderError(f"ORCH_BASE_URL has no host: {base_url!r}")
        if allowed_hosts and host not in {h.lower() for h in allowed_hosts}:
            raise ProviderError(f"refusing to call {host!r}: not in ORCH_ALLOWED_HOSTS ({', '.join(allowed_hosts)})")
        self.host = host
        self.api_key = api_key
        self.model_lead = model_lead
        self.model_worker = model_worker
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout_s = timeout_s
        self.retries = retries
        #: tag -> reasoning effort, from ORCH_REASONING_*. Empty means don't send it.
        self.reasoning_by_tag = {k: v for k, v in (reasoning_by_tag or {}).items() if v}

    # -- provider contract ---------------------------------------------------
    def complete(
        self,
        *,
        tag: str,
        system: str,
        user: str,
        model: str | None = None,
        metadata: dict | None = None,
    ) -> Completion:
        chosen = model or (self.model_lead if tag == "plan" else self.model_worker)
        if not chosen:
            raise ProviderError(f"no model configured for {tag!r}")

        payload: dict = {
            "model": chosen,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        effort = self.reasoning_by_tag.get(tag, "")
        if effort:
            # LM Studio added this in 0.4.8; older servers and non-reasoning models may
            # reject or ignore it, so a refusal is retried once without it below.
            payload["reasoning_effort"] = effort
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "orchestra-demo/0.1",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            body = json.dumps(payload).encode("utf-8")
            request = urllib.request.Request(  # noqa: S310
                f"{self.base_url}/chat/completions", data=body, headers=headers, method="POST"
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout_s) as response:  # noqa: S310
                    data = json.loads(response.read().decode("utf-8"))
                choice = data["choices"][0]
                if choice.get("finish_reason") == "length":
                    # A reply cut at the cap parses as malformed JSON and would be
                    # reported as "the model answered badly". Say what happened.
                    raise ProviderError(
                        f"{tag}: the reply was cut at max_tokens={self.max_tokens} "
                        "(finish_reason=length); raise ORCH_LLM_MAX_TOKENS or the model's context"
                    )
                usage = data.get("usage") or {}
                return Completion(
                    text=choice["message"]["content"],
                    model=data.get("model", chosen),
                    tokens_in=int(usage.get("prompt_tokens") or 0),
                    tokens_out=int(usage.get("completion_tokens") or 0),
                )
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:400]
                last_error = ProviderError(f"{tag}: HTTP {exc.code} from {self.host}: {detail}")
                if exc.code == 400 and "reasoning" in detail.lower() and "reasoning_effort" in payload:
                    # The server does not know the parameter: drop it and ask again
                    # rather than failing the unit for a hint it cannot use.
                    payload.pop("reasoning_effort", None)
                    continue
                if exc.code in {400, 401, 403, 404}:
                    break  # a request problem: retrying will not help
            except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError) as exc:
                last_error = ProviderError(f"{tag}: {type(exc).__name__}: {exc}")
            if attempt < self.retries:
                time.sleep(1.5 * (attempt + 1))
        raise last_error or ProviderError(f"{tag}: provider call failed")
