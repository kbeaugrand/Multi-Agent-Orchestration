"""Secrets by name, never by value.

The vault is a file outside the repository, mounted read-only into the container.
Nothing in this module hands a secret to a model: agents reference a name, the
broker resolves it at the moment of use, and every sink that writes text runs it
through :func:`redact` first.

What this does not claim: encryption at rest. In v1 the protection is file
permissions and the read-only mount, and the docs say so instead of implying more.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
MIN_REDACT_LEN = 8


class VaultError(RuntimeError):
    """Raised when the vault is missing, unreadable or malformed."""


@dataclass(frozen=True)
class Secret:
    name: str
    description: str


class Vault:
    """A read-only map of names to values, plus the redaction that protects them."""

    def __init__(self, path: Path | None) -> None:
        self.path = Path(path) if path else None
        self._values: dict[str, str] = {}
        self._descriptions: dict[str, str] = {}
        if self.path is not None:
            self._load(self.path)

    def _load(self, path: Path) -> None:
        if not path.is_file():
            raise VaultError(f"vault file not found: {path}")
        for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                raise VaultError(f"{path}:{number}: expected NAME=value")
            name, value = line.split("=", 1)
            name = name.strip()
            if not NAME.match(name):
                raise VaultError(f"{path}:{number}: invalid secret name {name!r}")
            # An inline "# comment" is a description, never part of the value.
            value, _, comment = value.partition("#")
            self._values[name] = value.strip()
            self._descriptions[name] = comment.strip()

    # -- reads --------------------------------------------------------------
    def names(self) -> list[Secret]:
        return [Secret(name, self._descriptions.get(name, "")) for name in sorted(self._values)]

    def has(self, name: str) -> bool:
        return name in self._values

    def get(self, name: str) -> str:
        """Resolve a secret. Callers hand the value to a process, never to a model."""
        if name not in self._values:
            raise VaultError(f"no such secret: {name}")
        return self._values[name]

    def resolve(self, reference: str) -> str:
        """Resolve ``secret://name``; refuse anything else."""
        if not reference.startswith("secret://"):
            raise VaultError(f"not a secret reference: {reference!r}")
        return self.get(reference[len("secret://") :])

    # -- protection ---------------------------------------------------------
    def redact(self, text: str) -> str:
        """Replace every known value with its name, longest value first."""
        out = text
        for name, value in sorted(self._values.items(), key=lambda item: -len(item[1])):
            if len(value) >= MIN_REDACT_LEN and value in out:
                out = out.replace(value, f"secret://{name}")
        return out

    def first_leak(self, text: str) -> str | None:
        """Return the name of the first secret whose value appears in ``text``."""
        for name, value in self._values.items():
            if len(value) >= MIN_REDACT_LEN and value in text:
                return name
        return None

    def env_for(self, wanted: dict[str, str]) -> dict[str, str]:
        """Build a child environment from ``NAME=secret://ref`` pairs.

        A plain value is refused: an unqualified secret in a config file is how
        they end up in a prompt.
        """
        resolved: dict[str, str] = {}
        for key, reference in wanted.items():
            resolved[key] = self.resolve(reference)
        return resolved

    def leaked(self, root: Path) -> list[tuple[str, str]]:
        """Return ``(file, secret name)`` for every secret value found under ``root``."""
        findings: list[tuple[str, str]] = []
        if not root.exists():
            return findings
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.stat().st_size > 5_000_000:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for name, value in self._values.items():
                if len(value) >= MIN_REDACT_LEN and value in text:
                    findings.append((str(path), name))
        return findings


class SecretInPrompt(RuntimeError):
    """Raised when a prompt about to be sent contains a live secret value."""


class GuardedProvider:
    """A provider that refuses to send a prompt carrying a secret value.

    The model is a trust boundary: once a value is in a prompt it has left the
    machine and no redaction downstream can bring it back. So this refuses
    instead of cleaning up after the fact.
    """

    def __init__(self, provider: Any, vault: Vault) -> None:
        self._provider = provider
        self._vault = vault
        self.name = getattr(provider, "name", "guarded")

    def complete(
        self,
        *,
        tag: str,
        system: str,
        user: str,
        model: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Any:
        for text in (system, user):
            leaked = self._vault.first_leak(text)
            if leaked:
                raise SecretInPrompt(f"refusing to send a prompt containing secret://{leaked} to the model")
        return self._provider.complete(tag=tag, system=system, user=user, model=model, metadata=metadata)

    def stream(
        self,
        *,
        tag: str,
        system: str,
        user: str,
        model: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Any:
        """The same refusal, before the first byte goes out, then the provider's own stream.

        A wrapper that hid the stream would silently turn every streamed call into a plain
        one, which is the kind of thing nobody notices until a console looks frozen (#259).
        """
        for text in (system, user):
            leaked = self._vault.first_leak(text)
            if leaked:
                raise SecretInPrompt(f"refusing to send a prompt containing secret://{leaked} to the model")
        inner = getattr(self._provider, "stream", None)
        if inner is None:
            completion = self._provider.complete(
                tag=tag, system=system, user=user, model=model, metadata=metadata
            )
            yield completion.text
            return {
                "model": completion.model,
                "tokens_in": completion.tokens_in,
                "tokens_out": completion.tokens_out,
                "truncation_warning": completion.truncation_warning,
            }
        return (yield from inner(tag=tag, system=system, user=user, model=model, metadata=metadata))


def from_env() -> Vault:
    """Build the vault from ``ORCH_VAULT_FILE``; absent means an empty vault."""
    path = os.environ.get("ORCH_VAULT_FILE", "").strip()
    return Vault(Path(path) if path else None)
