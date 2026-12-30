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
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .semantic import Item, SemanticIndex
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


def check_entry(scope: str, text: str, source: str, vault: Vault | None) -> None:
    """The three rules, checked before either backend writes anything."""
    if scope not in SCOPES:
        raise MemoryError_(f"unknown scope {scope!r}; one of {', '.join(sorted(SCOPES))}")
    if not source.strip():
        raise MemoryError_("an entry without a source is refused: memory must be traceable")
    if not text.strip():
        raise MemoryError_("an empty entry is not worth keeping")
    if vault is not None:
        leaked = vault.first_leak(text)
        if leaked is not None:
            raise MemoryError_(f"refused: the text contains secret://{leaked}")


def new_entry(scope: str, text: str, source: str, *, supersedes: str = "") -> Entry:
    """An entry with its id and digest, the same shape in both backends."""
    entry = Entry(
        id=f"mem-{hashlib.sha256((scope + text + source + _now()).encode()).hexdigest()[:12]}",
        scope=scope,
        text=text.strip(),
        source=source.strip(),
        ts=_now(),
        supersedes=supersedes,
    )
    entry.sha256 = _digest(entry.as_dict())
    return entry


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
        check_entry(scope, text, source, self.vault)
        if supersedes:
            known = {entry.id for entry in self.entries()}
            if supersedes not in known:
                raise MemoryError_(f"cannot supersede {supersedes!r}: no such entry")
        entry = new_entry(scope, text, source, supersedes=supersedes)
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


class Neo4jLongTerm:
    """The same entries, held by Neo4j: one node per entry, a SUPERSEDES edge.

    The three rules are the file backend's, checked before anything is sent, and the
    shape of an entry is the same, so `verify` re-hashes what the graph holds and the
    console can read either backend without knowing which one ran.
    """

    def __init__(self, client: Any, vault: Vault | None = None, semantic: SemanticIndex | None = None) -> None:
        self.client = client
        self.vault = vault
        #: The vector index, when one is configured: each entry written is embedded into it.
        self.semantic = semantic
        #: The constraint is created on the first write, so building the backend never
        #: needs the database to be up: memory must not fail a run that could start.
        self._ready = False

    def _ensure(self) -> None:
        if self._ready:
            return
        self.client.run("CREATE CONSTRAINT memory_id IF NOT EXISTS FOR (m:Memory) REQUIRE m.id IS UNIQUE")
        self._ready = True

    _COLUMNS = (
        "m.id AS id, m.scope AS scope, m.text AS text, m.source AS source, "
        "m.ts AS ts, coalesce(m.supersedes, '') AS supersedes, coalesce(m.sha256, '') AS sha256"
    )

    # -- writing ------------------------------------------------------------
    def write(self, scope: str, text: str, source: str, *, supersedes: str = "") -> Entry:
        check_entry(scope, text, source, self.vault)
        self._ensure()
        if supersedes and not self.client.run(
            "MATCH (m:Memory {id: $id}) RETURN m.id AS id", {"id": supersedes}
        ):
            raise MemoryError_(f"cannot supersede {supersedes!r}: no such entry")
        entry = new_entry(scope, text, source, supersedes=supersedes)
        self.client.run(
            "MERGE (m:Memory {id: $id})"
            " SET m.scope = $scope, m.text = $text, m.source = $source,"
            " m.ts = $ts, m.supersedes = $supersedes, m.sha256 = $sha256",
            {
                "id": entry.id,
                "scope": entry.scope,
                "text": entry.text,
                "source": entry.source,
                "ts": entry.ts,
                "supersedes": entry.supersedes,
                "sha256": entry.sha256,
            },
        )
        if supersedes:
            self.client.run(
                "MATCH (new:Memory {id: $id}), (old:Memory {id: $prev})"
                " MERGE (new)-[:SUPERSEDES]->(old)",
                {"id": entry.id, "prev": supersedes},
            )
        if self.semantic is not None:
            # The entry is in Neo4j already; the index is derived and cannot fail the write.
            if not entry.source.startswith("run:"):
                self.semantic.upsert([Item(entry.id, "memory", entry.text, entry.scope)])
            if supersedes:
                self.semantic.drop([supersedes])
        return entry

    def index_items(self) -> tuple[list[Item], list[str]]:
        """What the vector index should hold for entries, and the ids it must not."""
        current = self.client.run(
            "MATCH (m:Memory) WHERE NOT (m)<-[:SUPERSEDES]-(:Memory)"
            " AND NOT m.source STARTS WITH 'run:' RETURN m.id AS id, m.scope AS scope, m.text AS text"
        )
        stale = self.client.run(
            "MATCH (m:Memory) WHERE (m)<-[:SUPERSEDES]-(:Memory) OR m.source STARTS WITH 'run:' RETURN m.id AS id"
        )
        return (
            [Item(str(row.get("id", "")), "memory", str(row.get("text", "")), str(row.get("scope", "") or ""))
             for row in current],
            [str(row.get("id", "")) for row in stale],
        )

    # -- reading ------------------------------------------------------------
    def recent(self, limit: int) -> tuple[int, list[str], list[Entry]]:
        """The registry's count and id sample, plus only the facts the prompt can use."""
        current = "MATCH (m:Memory) WHERE NOT (m)<-[:SUPERSEDES]-(:Memory)"
        [row] = self.client.run(
            f"RETURN COUNT {{ {current} }} AS total,"
            f" COLLECT {{ {current} RETURN m.id ORDER BY m.ts LIMIT 50 }} AS ids,"
            f" COLLECT {{ {current} AND NOT m.source STARTS WITH 'run:'"
            " RETURN m { .* } ORDER BY m.ts DESC, m.id LIMIT $limit } AS recent",
            {"limit": limit},
        )
        entries = [Entry(**{key: str(item.get(key, "")) for key in Entry.__dataclass_fields__})
                   for item in row["recent"]]
        return row["total"], row["ids"], entries

    def entries(self) -> list[Entry]:
        rows = self.client.run(f"MATCH (m:Memory) RETURN {self._COLUMNS} ORDER BY m.ts")
        return [Entry(**{key: str(row.get(key, "")) for key in Entry.__dataclass_fields__}) for row in rows]

    def current(self, scope: str | None = None) -> list[Entry]:
        rows = self.client.run(
            "MATCH (m:Memory) WHERE NOT (m)<-[:SUPERSEDES]-(:Memory)"
            f" RETURN {self._COLUMNS} ORDER BY m.ts"
        )
        entries = [Entry(**{key: str(row.get(key, "")) for key in Entry.__dataclass_fields__}) for row in rows]
        return [entry for entry in entries if scope is None or entry.scope == scope]

    def history(self, entry_id: str) -> list[Entry]:
        rows = self.client.run(
            "MATCH path = (m:Memory {id: $id})-[:SUPERSEDES*0..]->(older:Memory)"
            " RETURN older.id AS id, older.scope AS scope, older.text AS text,"
            " older.source AS source, older.ts AS ts,"
            " coalesce(older.supersedes, '') AS supersedes,"
            " coalesce(older.sha256, '') AS sha256, length(path) AS depth"
            " ORDER BY depth DESC",
            {"id": entry_id},
        )
        return [
            Entry(**{key: str(row.get(key, "")) for key in Entry.__dataclass_fields__})
            for row in rows
        ]

    def verify(self) -> bool:
        return all(_digest(entry.as_dict()) == entry.sha256 for entry in self.entries())


#: Marks "ask the environment": a caller that already decided, even for none, passes its own.
_FROM_ENV: Any = object()


def open_long_term(store: Path, vault: Vault | None = None, env: dict[str, str] | None = None,
                   semantic: Any = _FROM_ENV) -> Any:
    """Neo4j when the environment configures one, the file store otherwise.

    The caller gets the same three methods either way; nothing else in the codebase
    has to know which backend it is talking to. With a graph, the vector index the caller
    passes - or the one the environment configures - follows every write.
    """
    from .neo4j_store import client_from_env

    source = env if env is not None else dict(os.environ)
    client = client_from_env(source)
    if client is not None:
        if semantic is _FROM_ENV:
            from .semantic import open_semantic

            semantic = open_semantic(source)
        return Neo4jLongTerm(client, vault, semantic)
    return LongTerm(store, vault)
