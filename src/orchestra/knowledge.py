"""The knowledge graph: entities, themes, and relations that carry their own knowledge.

Long-term memory used to be a flat list of sourced entries. A graph is not a flat list
with arrows drawn on top: what makes it worth having is that the things a run learned
about can be named, grouped, and related, and that a relation says something.

Three decisions shape this module:

* **A relation is a node, not only an edge.** Neo4j cannot hang a correction off an
  edge, and a relation must be sourced, correctable and verifiable like anything else.
  So a relation is written as `(:Entity)-[:SUBJECT]->(:Relation)-[:OBJECT]->(:Entity)`,
  and the relation node holds `predicate`, `statement`, `source`, `ts` and `sha256`.
* **The same three rules as memory.** A relation without a source is refused, a value
  the vault recognises is refused before the write, and a correction supersedes while
  the old statement stays readable.
* **The shape is closed.** `kind` and `predicate` come from fixed lists, so a typo is
  refused instead of quietly creating a category nobody queries.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any

from .vault import Vault

KINDS = {"person", "service", "file", "decision", "concept"}
PREDICATES = {
    "owns",
    "depends_on",
    "decided",
    "contradicts",
    "supersedes",
    "part_of",
    "uses",
    "blocks",
    "explains",
    "related_to",
}


class KnowledgeError(RuntimeError):
    """Raised when an entity, a theme or a relation cannot be written as asked."""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _digest(payload: dict[str, Any]) -> str:
    body = json.dumps({key: payload[key] for key in sorted(payload) if key != "sha256"}, sort_keys=True)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _id(prefix: str, *parts: str) -> str:
    return f"{prefix}-{hashlib.sha256((''.join(parts) + _now()).encode()).hexdigest()[:12]}"


@dataclass
class Entity:
    id: str
    name: str
    kind: str
    scope: str
    source: str
    ts: str
    sha256: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "scope": self.scope,
            "source": self.source,
            "ts": self.ts,
            "sha256": self.sha256,
        }


@dataclass
class Theme:
    id: str
    name: str
    source: str
    ts: str
    sha256: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "source": self.source, "ts": self.ts, "sha256": self.sha256}


@dataclass
class Relation:
    id: str
    predicate: str
    statement: str
    subject: str
    object: str
    source: str
    ts: str
    supersedes: str = ""
    sha256: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "predicate": self.predicate,
            "statement": self.statement,
            "subject": self.subject,
            "object": self.object,
            "source": self.source,
            "ts": self.ts,
            "supersedes": self.supersedes,
            "sha256": self.sha256,
        }


def check_entity(name: str, kind: str, source: str, vault: Vault | None) -> None:
    if not name.strip():
        raise KnowledgeError("an entity needs a name")
    if kind not in KINDS:
        raise KnowledgeError(f"unknown entity kind {kind!r}; one of {', '.join(sorted(KINDS))}")
    _check_source_and_secrets(f"{name} {kind}", source, vault)


def check_relation(predicate: str, statement: str, source: str, vault: Vault | None) -> None:
    if predicate not in PREDICATES:
        raise KnowledgeError(f"unknown predicate {predicate!r}; one of {', '.join(sorted(PREDICATES))}")
    if not statement.strip():
        raise KnowledgeError("a relation must say something: an empty statement is not knowledge")
    _check_source_and_secrets(f"{predicate} {statement}", source, vault)


def _check_source_and_secrets(text: str, source: str, vault: Vault | None) -> None:
    if not source.strip():
        raise KnowledgeError("a source is required: knowledge that cannot be traced is a rumour")
    if vault is not None:
        leaked = vault.first_leak(text)
        if leaked is not None:
            raise KnowledgeError(f"refused: the text contains secret://{leaked}")


class KnowledgeGraph:
    """Entities, themes and relations, over the same Neo4j client memory uses."""

    def __init__(self, client: Any, vault: Vault | None = None) -> None:
        self.client = client
        self.vault = vault
        self._ready = False

    # -- writing ------------------------------------------------------------
    def _ensure(self) -> None:
        if self._ready:
            return
        for label in ("Entity", "Theme", "Relation"):
            self.client.run(
                f"CREATE CONSTRAINT {label.lower()}_id IF NOT EXISTS"
                f" FOR (n:{label}) REQUIRE n.id IS UNIQUE"
            )
        self._ready = True

    def write_entity(self, name: str, kind: str, scope: str, source: str) -> Entity:
        check_entity(name, kind, source, self.vault)
        self._ensure()
        entity = Entity(
            id=_id("ent", name, kind, scope), name=name.strip(), kind=kind,
            scope=scope.strip() or "repository", source=source.strip(), ts=_now(),
        )
        entity.sha256 = _digest(entity.as_dict())
        self.client.run(
            "MERGE (e:Entity {id: $id}) SET e.name = $name, e.kind = $kind, e.scope = $scope,"
            " e.source = $source, e.ts = $ts, e.sha256 = $sha256",
            entity.as_dict(),
        )
        return entity

    def write_theme(self, name: str, source: str) -> Theme:
        _check_source_and_secrets(name, source, self.vault)
        self._ensure()
        theme = Theme(id=_id("thm", name), name=name.strip(), source=source.strip(), ts=_now())
        theme.sha256 = _digest(theme.as_dict())
        self.client.run(
            "MERGE (t:Theme {id: $id}) SET t.name = $name, t.source = $source, t.ts = $ts,"
            " t.sha256 = $sha256",
            theme.as_dict(),
        )
        return theme

    def write_relation(
        self,
        subject: Entity,
        predicate: str,
        statement: str,
        object_: Entity,
        source: str,
        *,
        supersedes: str = "",
    ) -> Relation:
        check_relation(predicate, statement, source, self.vault)
        self._ensure()
        relation = Relation(
            id=_id("rel", subject.id, predicate, object_.id),
            predicate=predicate,
            statement=statement.strip(),
            subject=subject.id,
            object=object_.id,
            source=source.strip(),
            ts=_now(),
            supersedes=supersedes,
        )
        relation.sha256 = _digest(relation.as_dict())
        self.client.run(
            "MERGE (r:Relation {id: $id}) SET r.predicate = $predicate, r.statement = $statement,"
            " r.source = $source, r.ts = $ts, r.supersedes = $supersedes, r.sha256 = $sha256",
            {key: value for key, value in relation.as_dict().items() if key not in {"subject", "object"}},
        )
        self.client.run(
            "MATCH (s:Entity {id: $subject}), (r:Relation {id: $id}) MERGE (s)-[:SUBJECT]->(r)",
            {"subject": subject.id, "id": relation.id},
        )
        self.client.run(
            "MATCH (r:Relation {id: $id}), (o:Entity {id: $object}) MERGE (r)-[:OBJECT]->(o)",
            {"id": relation.id, "object": object_.id},
        )
        if supersedes:
            self.client.run(
                "MATCH (new:Relation {id: $id}), (old:Relation {id: $prev})"
                " MERGE (new)-[:SUPERSEDES]->(old)",
                {"id": relation.id, "prev": supersedes},
            )
        return relation

    def link(self, memory_id: str, entity: Entity) -> None:
        """Say that an entry is about an entity."""
        self._ensure()
        self.client.run(
            "MATCH (m:Memory {id: $memory}), (e:Entity {id: $entity}) MERGE (m)-[:MENTIONS]->(e)",
            {"memory": memory_id, "entity": entity.id},
        )

    def file_under(self, entity: Entity, theme: Theme) -> None:
        """Put an entity in a theme."""
        self._ensure()
        self.client.run(
            "MATCH (e:Entity {id: $entity}), (t:Theme {id: $theme}) MERGE (e)-[:IN_THEME]->(t)",
            {"entity": entity.id, "theme": theme.id},
        )

    # -- reading ------------------------------------------------------------
    _ENTITY_COLUMNS = (
        "e.id AS id, e.name AS name, e.kind AS kind, e.scope AS scope,"
        " e.source AS source, e.ts AS ts, e.sha256 AS sha256"
    )

    def entities(self) -> list[Entity]:
        rows = self.client.run(f"MATCH (e:Entity) RETURN {self._ENTITY_COLUMNS} ORDER BY e.name")
        return [Entity(**{key: str(row.get(key, "")) for key in Entity.__dataclass_fields__}) for row in rows]

    def themes(self) -> list[Theme]:
        rows = self.client.run(
            "MATCH (t:Theme) RETURN t.id AS id, t.name AS name, t.source AS source, t.ts AS ts,"
            " t.sha256 AS sha256 ORDER BY t.name"
        )
        return [Theme(**{key: str(row.get(key, "")) for key in Theme.__dataclass_fields__}) for row in rows]

    def relations(self, entity_id: str = "") -> list[Relation]:
        statement = (
            "MATCH (s:Entity)-[:SUBJECT]->(r:Relation)-[:OBJECT]->(o:Entity)"
            " RETURN r.id AS id, r.predicate AS predicate, r.statement AS statement,"
            " s.id AS subject, o.id AS object, r.source AS source, r.ts AS ts,"
            " coalesce(r.supersedes, '') AS supersedes, coalesce(r.sha256, '') AS sha256"
        )
        parameters: dict[str, Any] = {}
        if entity_id:
            statement += " WHERE s.id = $entity OR o.id = $entity"
            parameters["entity"] = entity_id
        statement += " ORDER BY r.ts"
        rows = self.client.run(statement, parameters)
        return [
            Relation(
                id=str(row.get("id", "")),
                predicate=str(row.get("predicate", "")),
                statement=str(row.get("statement", "")),
                subject=str(row.get("subject", "")),
                object=str(row.get("object", "")),
                source=str(row.get("source", "")),
                ts=str(row.get("ts", "")),
                supersedes=str(row.get("supersedes", "") or ""),
                sha256=str(row.get("sha256", "") or ""),
            )
            for row in rows
        ]

    def current_relations(self, entity_id: str = "") -> list[Relation]:
        superseded = {relation.supersedes for relation in self.relations() if relation.supersedes}
        return [relation for relation in self.relations(entity_id) if relation.id not in superseded]

    def themes_of(self, entity: Entity) -> list[str]:
        rows = self.client.run(
            "MATCH (e:Entity {id: $entity})-[:IN_THEME]->(t:Theme) RETURN t.name AS name ORDER BY t.name",
            {"entity": entity.id},
        )
        return [str(row.get("name", "")) for row in rows]

    def entities_of(self, memory_id: str) -> list[str]:
        rows = self.client.run(
            "MATCH (m:Memory {id: $memory})-[:MENTIONS]->(e:Entity) RETURN e.name AS name ORDER BY e.name",
            {"memory": memory_id},
        )
        return [str(row.get("name", "")) for row in rows]

    def verify(self) -> bool:
        """Every node still hashes to what it claims."""
        if not all(_digest(entity.as_dict()) == entity.sha256 for entity in self.entities()):
            return False
        if not all(_digest(theme.as_dict()) == theme.sha256 for theme in self.themes()):
            return False
        return all(_digest(relation.as_dict()) == relation.sha256 for relation in self.relations())
