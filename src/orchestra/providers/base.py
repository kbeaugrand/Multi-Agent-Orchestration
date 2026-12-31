"""Provider contract shared by every model backend."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


class ProviderError(RuntimeError):
    """Raised when a backend cannot answer."""


@dataclass(frozen=True)
class Completion:
    text: str
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    #: Set when the server says it read far less than we sent: a local model silently
    #: truncates a prompt to its context window, and the answer then looks merely bad (#191).
    truncation_warning: str = ""
    #: Set when a streamed answer stopped early: ``text`` is what arrived before it stopped.
    stream_error: str = ""


@runtime_checkable
class Provider(Protocol):
    name: str

    def complete(
        self,
        *,
        tag: str,
        system: str,
        user: str,
        model: str | None = None,
        metadata: dict | None = None,
    ) -> Completion:
        """Return one completion.

        ``tag`` names the call site (plan, curate, work, classify, verify, skill) and ``metadata``
        carries structured context a deterministic backend can use.
        """


def streamed(
    provider: Any,
    *,
    on_delta: Callable[[str], None] | None = None,
    **request: Any,
) -> Completion:
    """One completion, handed over as it is written when the backend can stream.

    A backend that cannot stream is called exactly as before, so no caller has to know which
    kind it holds. A stream that stops halfway is not a lost answer: what arrived comes back
    in ``text``, with ``stream_error`` saying why it stopped (#259).

    ``on_delta`` receives each piece in order. It is a display, not the result: a callback
    that fails - a detached console, a closed terminal - never costs the answer.
    """
    stream = getattr(provider, "stream", None)
    if not callable(stream):
        return provider.complete(**request)
    try:
        # A backend whose "stream" is not one - a test double, a provider that changed its
        # mind - is called the plain way rather than failing a run over it.
        writer = iter(stream(**request))
    except TypeError:
        return provider.complete(**request)

    parts: list[str] = []

    def note(piece: str) -> None:
        parts.append(piece)
        if on_delta is not None:
            with contextlib.suppress(Exception):
                on_delta(piece)

    while True:
        try:
            piece = next(writer)
        except StopIteration as stop:
            details = stop.value if isinstance(stop.value, dict) else {}
            return Completion(text="".join(parts), **details)
        except ProviderError as exc:
            return Completion(
                text="".join(parts),
                model=str(request.get("model") or getattr(provider, "name", "")),
                stream_error=str(exc),
            )
        note(piece)
