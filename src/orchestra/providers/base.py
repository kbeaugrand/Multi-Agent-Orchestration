"""Provider contract shared by every model backend."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


class ProviderError(RuntimeError):
    """Raised when a backend cannot answer."""


@dataclass(frozen=True)
class Completion:
    text: str
    model: str
    tokens_in: int = 0
    tokens_out: int = 0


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
