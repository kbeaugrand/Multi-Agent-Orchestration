"""Agents in the vector store: a specialist found by what it is for (#198).

The same store as skills, under its own kind. The two are kept apart on purpose: a skill
answers "how is this kind of work done", an agent answers "who does it, with what judgement",
and mixing them would let a procedure outrank a specialist for the same query.

The catalogue stays the source of truth - name, version, sha, tools - and the words stay in
the agent folder. This module keeps only the derived vectors and answers "which stored agent
is about this task".
"""

from __future__ import annotations

import re
from typing import Any

from ..semantic import Item, SemanticIndex
from ..skills.index import DEFAULT_MIN_SCORE, SEARCH_LIMIT, Match

#: The metadata kind the index files a unit agent under. Separate from `skill` by design.
AGENT_KIND = "agent"

_ID = re.compile(r"^agent:(?P<name>[a-z0-9][a-z0-9-]{0,48}):v(?P<version>\d{1,6})$")


def agent_id(name: str, version: int) -> str:
    """The vector id of one version: the name and the version, nothing else."""
    return f"agent:{name}:v{int(version)}"


def parse_agent_id(value: str) -> tuple[str, int] | None:
    """The name and version a vector id stands for, or None when it is not an agent id."""
    found = _ID.match(value.strip())
    if not found:
        return None
    return found.group("name"), int(found.group("version"))


def item_for(*, name: str, version: int, description: str = "", charter: str = "", method: str = "") -> Item:
    """What gets embedded for one version: what it is called, what it is for, and who it is."""
    text = "\n\n".join(part.strip() for part in (name, description, charter, method) if part.strip())
    return Item(agent_id(name, version), AGENT_KIND, text, "")


class AgentIndex:
    """The agent side of the vector store, or a courteous no when there is none."""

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
        """Remove one version from the index, for curation to call when it retires an agent."""
        if self.semantic is None:
            return False
        return self.semantic.drop([agent_id(name, version)])

    def search(self, task: str, limit: int = SEARCH_LIMIT) -> list[Match] | None:
        """The nearest agents, closest first, above the threshold. None means it could not ask."""
        if self.semantic is None:
            return None
        hits = self.semantic.search(task, kinds=(AGENT_KIND,), limit=limit)
        if hits is None:
            return None
        matches: list[Match] = []
        for hit in hits:
            found = parse_agent_id(hit.id)
            if found is None:
                continue
            matches.append(Match(found[0], found[1], 1.0 - float(hit.distance)))
        offered = [match for match in matches if match.score >= self.min_score]
        return sorted(offered, key=lambda match: match.score, reverse=True)

    def best(self, task: str) -> tuple[Match | None, str]:
        """The best match and, when there is none, the sentence that says why."""
        if self.semantic is None:
            return None, "the agent index was not consulted"
        matches = self.search(task)
        if matches is None:
            return None, "the agent index could not be reached"
        if not matches:
            return None, f"no agent scored at least {self.min_score:.2f}"
        return matches[0], ""
