"""Skills in the vector store: a procedure found by what it is for (#194).

The catalogue stays the source of truth. A skill's name, version, digest, gate and path live
in SQLite and the words stay on disk; this module keeps only the derived index - one vector
per registered version, keyed by name and version - and answers "which stored procedure is
about this task", which an exact name lookup cannot answer.

Two decisions shape it:

* **One vector per version, replaced in place.** The id carries the name and the version, so
  re-registering a skill overwrites its own vector and an older version keeps its own row
  until curation says what to do with it.
* **Silence is not a match.** No vector API means the index cannot answer, and the caller is
  told so (`None`) instead of being handed an empty list. The run then falls back to the exact
  lookup and the report says the index was not consulted, rather than pretending it searched.

The score is the cosine similarity the store implies: `1 - distance`, so 1.0 is the same text
and 0.0 is unrelated. The threshold is the caller's, because what counts as "near enough to
offer a procedure" is a decision about the run, not about the store.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..semantic import Item, SemanticIndex

#: The metadata kind the index files a skill under, next to memory, entity and relation.
SKILL_KIND = "skill"
#: Below this score a skill is not offered. Deliberately cautious: a wrong procedure in a
#: contract is worse than none, and the exact lookup still runs as the fallback.
DEFAULT_MIN_SCORE = 0.35
#: How many neighbours the index returns before the caller filters them by kind and gate.
SEARCH_LIMIT = 5

_ID = re.compile(r"^skill:(?P<name>[a-z0-9][a-z0-9._-]{0,60}):v(?P<version>\d{1,6})$")


def skill_id(name: str, version: int) -> str:
    """The vector id of one version: the name and the version, nothing else."""
    return f"skill:{name}:v{int(version)}"


def parse_skill_id(value: str) -> tuple[str, int] | None:
    """The name and version a vector id stands for, or None when it is not a skill id."""
    found = _ID.match(value.strip())
    if not found:
        return None
    return found.group("name"), int(found.group("version"))


@dataclass(frozen=True)
class Match:
    """One neighbour of the query, with the score it earned."""

    name: str
    version: int
    score: float

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "version": self.version, "score": round(self.score, 4)}


def item_for(
    *,
    name: str,
    version: int,
    description: str = "",
    task_kind: str = "",
    procedure: str = "",
) -> Item:
    """What gets embedded for one version: what it is called, what it is for, and how it runs.

    The procedure is part of the text on purpose: two skills with the same description but
    different steps are different procedures, and a search for the steps should find them.
    """
    text = "\n\n".join(part.strip() for part in (name, description, procedure) if part.strip())
    return Item(skill_id(name, version), SKILL_KIND, text, task_kind.strip())


class SkillIndex:
    """The skill side of the vector store, or a courteous no when there is none."""

    def __init__(self, semantic: SemanticIndex | None, *, min_score: float = DEFAULT_MIN_SCORE) -> None:
        self.semantic = semantic
        self.min_score = min_score

    @property
    def available(self) -> bool:
        return self.semantic is not None

    def index(self, **fields: Any) -> bool:
        """Embed one registered version. False means it was not written, never that it failed loudly."""
        if self.semantic is None:
            return False
        return self.semantic.upsert([item_for(**fields)])

    def drop(self, name: str, version: int) -> bool:
        """Remove one version from the index, for curation to call when it retires a skill."""
        if self.semantic is None:
            return False
        return self.semantic.drop([skill_id(name, version)])

    def search(self, task: str, limit: int = SEARCH_LIMIT) -> list[Match] | None:
        """The nearest skills, closest first, above the threshold. None means it could not ask."""
        if self.semantic is None:
            return None
        hits = self.semantic.search(task, kinds=(SKILL_KIND,), limit=limit)
        if hits is None:
            return None
        matches: list[Match] = []
        for hit in hits:
            found = parse_skill_id(hit.id)
            if found is None:
                continue
            matches.append(Match(found[0], found[1], 1.0 - float(hit.distance)))
        offered = [match for match in matches if match.score >= self.min_score]
        return sorted(offered, key=lambda match: match.score, reverse=True)

    def best(self, task: str) -> tuple[Match | None, str]:
        """The best match and, when there is none, the sentence that says why."""
        if self.semantic is None:
            return None, "the index was not consulted"
        matches = self.search(task)
        if matches is None:
            return None, "the index could not be reached"
        if not matches:
            return None, f"nothing scored at least {self.min_score:.2f}"
        return matches[0], ""

    def reindex(self, rows: list[dict[str, Any]], procedures: dict[str, str] | None = None) -> dict[str, int]:
        """Embed every validated version the catalogue holds, for `orchestra reindex-skills`.

        `procedures` maps a skill path to the text read from it, so this module never touches
        the filesystem: the caller owns where the words come from.
        """
        if self.semantic is None:
            return {"indexed": 0, "removed": 0}
        wanted: list[Item] = []
        for row in rows:
            if row.get("gate") != "passed":
                continue
            path = str(row.get("path", ""))
            wanted.append(
                item_for(
                    name=str(row.get("name", "")),
                    version=int(row.get("version", 0)),
                    description=str(row.get("description", "")),
                    task_kind=str(row.get("task_kind", "")),
                    procedure=(procedures or {}).get(path, ""),
                )
            )
        if not wanted:
            return {"indexed": 0, "removed": 0}
        written = self.semantic.upsert(wanted)
        return {"indexed": len(wanted) if written else 0, "removed": 0}
