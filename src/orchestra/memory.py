"""Two kinds of memory: what this run knows, and what survives it.

Short term is a dictionary that dies with the process, so a long run does not have to
re-read the registry to remember what it just did. Long term is a file of entries that
survive, and it follows the same posture as the catalog:

- append-only: a correction is a new entry that supersedes an older one, and the older
  one stays readable, so "why does it think that" always has an answer;
- sourced: an entry without a source is refused, because memory that cannot be traced
  is a rumour;
- checked: a value from the vault is refused before it is written, and the refusal is
  recorded rather than swallowed.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .vault import Vault

SCOPES = {"repository", "task", "person", "decision"}
ID = re.compile(r"^mem-[0-9a-f]{12}$")


class MemoryError_(RuntimeError):
    """Raised when an entry cannot be written as asked."""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _digest(entry: dict[str, Any]) -> str:
    body = json.dumps({key: entry[key] for key in sorted(entry) if key != "sha256"}, sort_keys=True)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@dataclass
class Entry:
    id: str
    scope: str
    text: str
    source: str
    ts: str
    supersedes: str = ""
    sha256: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "scope": self.scope,
            "text": self.text,
            "source": self.source,
            "ts": self.ts,
            "supersedes": self.supersedes,
            "sha256": self.sha256,
        }


@dataclass
class ShortTerm:
    """What this run has established so far. Gone when the process is."""

    facts: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def remember(self, key: str, text: str) -> None:
        self.facts[key] = text

    def note(self, text: str) -> None:
        self.notes.append(text)

    def recall(self, key: str) -> str | None:
        return self.facts.get(key)

    def summary(self) -> dict[str, Any]:
        return {"facts": dict(self.facts), "notes": list(self.notes)}


class LongTerm:
    """An append-only file of sourced entries, one JSON object per line."""

    def __init__(self, store: Path, vault: Vault | None = None) -> None:
        self.path = Path(store) / "memory.jsonl"
        self.vault = vault

    # -- writing ------------------------------------------------------------
    def write(
        self,
        scope: str,
        text: str,
        source: str,
        *,
        supersedes: str = "",
    ) -> Entry:
        if scope not in SCOPES:
            raise MemoryError_(f"unknown scope {scope!r}; one of {', '.join(sorted(SCOPES))}")
        if not source.strip():
            raise MemoryError_("an entry without a source is refused: memory must be traceable")
        if not text.strip():
            raise MemoryError_("an empty entry is not worth keeping")
        if self.vault is not None:
            leaked = self.vault.first_leak(text)
            if leaked is not None:
                raise MemoryError_(f"refused: the text contains secret://{leaked}")
        if supersedes:
            known = {entry.id for entry in self.entries()}
            if supersedes not in known:
                raise MemoryError_(f"cannot supersede {supersedes!r}: no such entry")
        entry = Entry(
            id=f"mem-{hashlib.sha256((scope + text + source + _now()).encode()).hexdigest()[:12]}",
            scope=scope,
            text=text.strip(),
            source=source.strip(),
            ts=_now(),
            supersedes=supersedes,
        )
        entry.sha256 = _digest(entry.as_dict())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry.as_dict(), sort_keys=True) + "\n")
        return entry

    # -- reading ------------------------------------------------------------
    def entries(self) -> list[Entry]:
        if not self.path.is_file():
            return []
        found: list[Entry] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
            except ValueError:
                continue
            found.append(Entry(**raw))
        return found

    def current(self, scope: str | None = None) -> list[Entry]:
        """The live entries: everything that has not been superseded."""
        entries = self.entries()
        superseded = {entry.supersedes for entry in entries if entry.supersedes}
        return [
            entry for entry in entries if entry.id not in superseded and (scope is None or entry.scope == scope)
        ]

    def history(self, entry_id: str) -> list[Entry]:
        """One fact's trail, oldest first: the entry, what it replaced, what replaced it."""
        chain: list[Entry] = []
        current: str | None = entry_id
        by_id = {entry.id: entry for entry in self.entries()}
        while current and current in by_id:
            entry = by_id[current]
            chain.append(entry)
            current = entry.supersedes or None
        return list(reversed(chain))

    def verify(self) -> bool:
        """Every entry still hashes to what it claims."""
        return all(_digest(entry.as_dict()) == entry.sha256 for entry in self.entries())
