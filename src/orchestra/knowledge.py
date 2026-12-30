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
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .semantic import Item, SemanticIndex
from .vault import Vault

KINDS = {"person", "service", "file", "decision", "concept"}
PREDICATES = {
    "owns",
    "depends_on",
    "decided",
    "contradicts",
    "supersedes",
    "part_of",
    "has_member",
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


def _id(prefix: str, *parts: str, unique: bool = False) -> str:
    """An id from its parts, plus entropy when two writes must not collide.

    An entity is idempotent: the same name, kind and scope is the same entity. A
    relation and a filing are not - two corrections in the same second are two
    statements - so they carry entropy, and the same second cannot merge them into one.
    """
    entropy = uuid.uuid4().hex[:8] if unique else ""
    return f"{prefix}-{hashlib.sha256((''.join(parts) + _now() + entropy).encode()).hexdigest()[:12]}"


@dataclass
class Entity:
    id: str
    name: str
    kind: str
    scope: str
    source: str
    ts: str
    sha256: str = ""
    #: Names this entity absorbed when duplicates were merged into it.
    aliases: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "scope": self.scope,
            "source": self.source,
            "ts": self.ts,
            "sha256": self.sha256,
            "aliases": list(self.aliases),
        }


@dataclass
class Filing:
    """Which theme an entity sits in, as a node so a re-filing can supersede it."""

    id: str
    entity: str
    theme: str
    source: str
    ts: str
    supersedes: str = ""
    sha256: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "entity": self.entity,
            "theme": self.theme,
            "source": self.source,
            "ts": self.ts,
            "supersedes": self.supersedes,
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


@dataclass(frozen=True)
class Recall:
    """One line the graph can give back, with the source that said it.

    Every line carries its source because a line without one is a claim the run cannot
    check, and a prompt is exactly where an unsourced claim becomes a belief.
    """

    kind: str
    text: str
    source: str
    id: str = ""

    def line(self) -> str:
        return f"- [{self.kind}] {self.text} (source: {self.source})"


#: What a recall may inject by default. A cap is not politeness: an unbounded graph in a
#: prompt is how a context window dies.
RECALL_ENTRIES = 8
RECALL_RELATIONS = 6
#: Entities a semantic recall expands from. Each one pulls its own relations and entries in,
#: so this bounds how far one question can spread through the graph.
RECALL_ANCHORS = 4


@dataclass(frozen=True)
class SemanticRecall:
    """What a semantic recall found, and how it got there, for the run's record."""

    lines: list[Recall]
    #: Neighbours the index returned, how many the reranker looked at, how many it refused.
    candidates: int = 0
    judged: int = 0
    rejected_ids: frozenset[str] = frozenset()
    #: Lines that arrived by walking the graph from a hit, not by being near the question.
    expanded: int = 0

    @property
    def dropped(self) -> int:
        return len(self.rejected_ids)


def mentions_name(text: str, name: str) -> bool:
    """Whether a name appears in the text as a word, not as part of a longer one."""
    cleaned = name.strip()
    return bool(cleaned and re.search(rf"(?<!\w){re.escape(cleaned)}(?!\w)", text, re.IGNORECASE))


def entity_text(name: str, kind: str, aliases: list[str] | tuple[str, ...] = ()) -> str:
    """The sentence that stands for an entity in the vector index."""
    text = f"{name} ({kind})"
    return f"{text}, also known as {', '.join(aliases)}" if aliases else text


def relation_line(subject: str, predicate: str, object_: str, statement: str) -> str:
    """One relation as a sentence: what a recall injects and what the reranker reads."""
    return f"{subject} {predicate} {object_}: {statement}"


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

    def __init__(self, client: Any, vault: Vault | None = None, semantic: SemanticIndex | None = None) -> None:
        self.client = client
        self.vault = vault
        #: The vector index, when one is configured. Every write below keeps it in step.
        self.semantic = semantic
        self._ready = False

    def _index(self, items: list[Item], drop: list[str] | None = None) -> None:
        """Keep the vector index in step with a write that already reached Neo4j.

        The index is derived data: it cannot fail the write, and `reindex-memory` repairs
        whatever it missed.
        """
        if self.semantic is None:
            return
        self.semantic.upsert(items)
        if drop:
            self.semantic.drop(drop)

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
            " e.source = $source, e.ts = $ts, e.sha256 = $sha256, e.aliases = $aliases",
            entity.as_dict(),
        )
        self._index([Item(entity.id, "entity", entity_text(entity.name, entity.kind), entity.scope)])
        return entity

    def merge_entities(self, name: str, kind: str, scope: str, duplicates: list[Entity], source: str) -> Entity:
        """Merge duplicates into one entity without erasing any of them.

        The survivor names what it absorbed, and each duplicate is superseded: reads
        resolve through that chain, so a relation that pointed at a duplicate still
        answers under the surviving name, and the duplicate stays readable.
        """
        if not duplicates:
            raise KnowledgeError("a merge needs at least one duplicate to absorb")
        check_entity(name, kind, source, self.vault)
        survivor = Entity(
            id=_id("ent", name, kind, scope), name=name.strip(), kind=kind,
            scope=scope.strip() or "repository", source=source.strip(), ts=_now(),
            aliases=[duplicate.name for duplicate in duplicates],
        )
        survivor.sha256 = _digest(survivor.as_dict())
        self._ensure()
        self.client.run(
            "MERGE (e:Entity {id: $id}) SET e.name = $name, e.kind = $kind, e.scope = $scope,"
            " e.source = $source, e.ts = $ts, e.sha256 = $sha256, e.aliases = $aliases",
            survivor.as_dict(),
        )
        for duplicate in duplicates:
            self.client.run(
                "MATCH (new:Entity {id: $id}), (old:Entity {id: $prev})"
                " MERGE (new)-[:SUPERSEDES]->(old)",
                {"id": survivor.id, "prev": duplicate.id},
            )
        self._index(
            [Item(survivor.id, "entity", entity_text(survivor.name, survivor.kind, survivor.aliases), survivor.scope)],
            drop=[duplicate.id for duplicate in duplicates],
        )
        return survivor

    def resolve(self, entity_id: str) -> str:
        """Follow the merge chain to the entity that survives, if any."""
        rows = self.client.run(
            "MATCH (new:Entity)-[:SUPERSEDES]->(old:Entity {id: $id}) RETURN new.id AS id LIMIT 1",
            {"id": entity_id},
        )
        if not rows:
            return entity_id
        successor = str(rows[0].get("id", ""))
        return self.resolve(successor) if successor and successor != entity_id else entity_id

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
            id=_id("rel", subject.id, predicate, object_.id, unique=True),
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
        self._index(
            [Item(relation.id, "relation",
                  relation_line(subject.name, predicate.replace("_", " "), object_.name, relation.statement))],
            drop=[supersedes] if supersedes else None,
        )
        return relation

    def link(self, memory_id: str, entity: Entity, source: str = "") -> bool:
        """Say that an entry is about an entity, and who said so; False when the entry is not here.

        The edge carries the source that drew it, which is not always the entry's: a
        later run may link an entry an earlier one wrote. Linking twice is one edge.
        Both ends were checked when they were written, so the link adds no text.
        """
        linked, _ = self.link_status(memory_id, entity, source)
        return linked

    def link_status(self, memory_id: str, entity: Entity, source: str) -> tuple[bool, bool]:
        """Return (linked, created). Only the first writer's ID survives the merge."""
        self._ensure()
        rows = self.client.run(
            "MATCH (m:Memory {id: $memory}), (e:Entity {id: $entity})"
            " MERGE (m)-[r:MENTIONS]->(e) ON CREATE SET r.source = $source, r.ts = $ts, r.id = $id"
            " RETURN m.id AS id, r.id = $id AS created",
            {"memory": memory_id, "entity": entity.id, "source": source.strip(), "ts": _now(),
             "id": _id("mention", memory_id, entity.id, unique=True)},
        )
        return bool(rows), bool(rows and rows[0].get("created"))

    def file_under(self, entity: Entity, theme: Theme, source: str, *, supersedes: str = "") -> Filing:
        """Put an entity in a theme, as a node so a re-filing can supersede it."""
        _check_source_and_secrets(entity.name, source, self.vault)
        self._ensure()
        filing = Filing(
            id=_id("fil", entity.id, theme.id, unique=True), entity=entity.id, theme=theme.id,
            source=source.strip(), ts=_now(), supersedes=supersedes,
        )
        filing.sha256 = _digest(filing.as_dict())
        self.client.run(
            "MERGE (f:Filing {id: $id}) SET f.entity = $entity, f.theme = $theme, f.source = $source,"
            " f.ts = $ts, f.supersedes = $supersedes, f.sha256 = $sha256",
            filing.as_dict(),
        )
        self.client.run(
            "MATCH (e:Entity {id: $entity}), (f:Filing {id: $id}) MERGE (e)-[:FILED]->(f)",
            {"entity": entity.id, "id": filing.id},
        )
        self.client.run(
            "MATCH (f:Filing {id: $id}), (t:Theme {id: $theme}) MERGE (f)-[:INTO]->(t)",
            {"id": filing.id, "theme": theme.id},
        )
        if supersedes:
            self.client.run(
                "MATCH (new:Filing {id: $id}), (old:Filing {id: $prev})"
                " MERGE (new)-[:SUPERSEDES]->(old)",
                {"id": filing.id, "prev": supersedes},
            )
        return filing

    def filings(self) -> list[Filing]:
        rows = self.client.run(
            "MATCH (f:Filing) RETURN f.id AS id, f.entity AS entity, f.theme AS theme,"
            " f.source AS source, f.ts AS ts, coalesce(f.supersedes, '') AS supersedes,"
            " coalesce(f.sha256, '') AS sha256 ORDER BY f.ts"
        )
        return [Filing(**{key: str(row.get(key, "")) for key in Filing.__dataclass_fields__}) for row in rows]

    def current_filings(self) -> list[Filing]:
        superseded = {filing.supersedes for filing in self.filings() if filing.supersedes}
        return [filing for filing in self.filings() if filing.id not in superseded]

    # -- reading ------------------------------------------------------------
    _ENTITY_COLUMNS = (
        "e.id AS id, e.name AS name, e.kind AS kind, e.scope AS scope,"
        " e.source AS source, e.ts AS ts, e.sha256 AS sha256, coalesce(e.aliases, []) AS aliases"
    )

    def entities(self) -> list[Entity]:
        rows = self.client.run(f"MATCH (e:Entity) RETURN {self._ENTITY_COLUMNS} ORDER BY e.name")
        return [
            Entity(
                id=str(row.get("id", "")),
                name=str(row.get("name", "")),
                kind=str(row.get("kind", "")),
                scope=str(row.get("scope", "")),
                source=str(row.get("source", "")),
                ts=str(row.get("ts", "")),
                sha256=str(row.get("sha256", "")),
                aliases=[str(alias) for alias in (row.get("aliases") or [])],
            )
            for row in rows
        ]

    def themes(self) -> list[Theme]:
        rows = self.client.run(
            "MATCH (t:Theme) RETURN t.id AS id, t.name AS name, t.source AS source, t.ts AS ts,"
            " t.sha256 AS sha256 ORDER BY t.name"
        )
        return [Theme(**{key: str(row.get(key, "")) for key in Theme.__dataclass_fields__}) for row in rows]

    def relations(self, entity_id: str = "") -> list[Relation]:
        statement = "MATCH (s:Entity)-[:SUBJECT]->(r:Relation)-[:OBJECT]->(o:Entity)"
        parameters: dict[str, Any] = {}
        if entity_id:
            # Cypher wants WHERE before RETURN, and a filter appended after it is a
            # syntax error the database reports at run time, not at import.
            statement += " WHERE s.id = $entity OR o.id = $entity"
            parameters["entity"] = entity_id
        statement += (
            " RETURN r.id AS id, r.predicate AS predicate, r.statement AS statement,"
            " s.id AS subject, o.id AS object, r.source AS source, r.ts AS ts,"
            " coalesce(r.supersedes, '') AS supersedes, coalesce(r.sha256, '') AS sha256"
            " ORDER BY r.ts"
        )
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
        superseded = {filing.supersedes for filing in self.filings() if filing.supersedes}
        rows = self.client.run(
            "MATCH (e:Entity {id: $entity})-[:FILED]->(f:Filing)-[:INTO]->(t:Theme)"
            " RETURN f.id AS filing, t.name AS name ORDER BY t.name",
            {"entity": entity.id},
        )
        return [str(row.get("name", "")) for row in rows if str(row.get("filing", "")) not in superseded]

    def entities_of(self, memory_id: str) -> list[str]:
        rows = self.client.run(
            "MATCH (m:Memory {id: $memory})-[:MENTIONS]->(e:Entity) RETURN e.name AS name ORDER BY e.name",
            {"memory": memory_id},
        )
        return [str(row.get("name", "")) for row in rows]

    def mentions(self) -> list[dict[str, str]]:
        """Which entry mentions which entity, in one round trip."""
        rows = self.client.run(
            "MATCH (m:Memory)-[:MENTIONS]->(e:Entity)"
            " RETURN m.id AS memory, e.id AS entity, e.name AS entity_name, e.kind AS kind"
            " ORDER BY m.id, e.name"
        )
        return [
            {
                "memory": str(row.get("memory", "")),
                "entity": str(row.get("entity", "")),
                "entity_name": str(row.get("entity_name", "")),
                "kind": str(row.get("kind", "") or ""),
            }
            for row in rows
        ]

    def membership(self) -> list[dict[str, str]]:
        """Which entity sits in which theme, in one round trip."""
        superseded = {filing.supersedes for filing in self.filings() if filing.supersedes}
        rows = self.client.run(
            "MATCH (e:Entity)-[:FILED]->(f:Filing)-[:INTO]->(t:Theme)"
            " RETURN f.id AS filing, e.id AS entity, e.name AS entity_name, t.name AS theme"
            " ORDER BY t.name, e.name"
        )
        rows = [row for row in rows if str(row.get("filing", "")) not in superseded]
        return [
            {
                "entity": str(row.get("entity", "")),
                "entity_name": str(row.get("entity_name", "")),
                "theme": str(row.get("theme", "")),
            }
            for row in rows
        ]

    # -- recall -------------------------------------------------------------
    def _recall_entries(self, *, names: list[str] | None = None, scope: str = "",
                        limit: int = RECALL_ENTRIES) -> list[Recall]:
        """Current entries, newest first: the ones about these entities, or in this scope."""
        if limit <= 0:
            return []
        columns = "m.id AS id, m.text AS text, m.source AS source, m.ts AS ts"
        current = " WHERE NOT (m)<-[:SUPERSEDES]-(:Memory)"
        if names is not None:
            if not names:
                return []
            statement = (
                "MATCH (m:Memory)-[:MENTIONS]->(e:Entity)"
                + current
                + " AND e.name IN $names"
                + f" RETURN {columns} ORDER BY m.ts DESC LIMIT $limit"
            )
            rows = self.client.run(statement, {"names": sorted(names), "limit": limit})
        else:
            statement = (
                "MATCH (m:Memory)"
                + current
                + " AND m.scope = $scope"
                + f" RETURN {columns} ORDER BY m.ts DESC LIMIT $limit"
            )
            rows = self.client.run(statement, {"scope": scope, "limit": limit})
        return [
            Recall("entry", str(row.get("text", "")), str(row.get("source", "")), str(row.get("id", "")))
            for row in rows
        ]

    def _recall_relations(self, entity_ids: set[str], limit: int) -> list[Recall]:
        """The relations one hop out from these entities, each with its statement."""
        if not entity_ids or limit <= 0:
            return []
        names = {entity.id: entity.name for entity in self.entities()}
        found = [
            relation
            for relation in self.current_relations()
            if relation.subject in entity_ids or relation.object in entity_ids
        ]
        found.sort(key=lambda relation: relation.ts, reverse=True)
        return [
            Recall(
                "relation",
                relation_line(names.get(relation.subject, relation.subject), relation.predicate,
                              names.get(relation.object, relation.object), relation.statement),
                relation.source,
                relation.id,
            )
            for relation in found[:limit]
        ]

    def recall_entity(self, name: str, *, relations_limit: int = RECALL_RELATIONS) -> list[Recall]:
        """An entity's relations, one hop out, through the merge chain."""
        wanted = {name.strip().lower()}
        ids = {
            entity.id
            for entity in self.entities()
            if entity.name.strip().lower() in wanted
            or any(alias.strip().lower() in wanted for alias in entity.aliases)
        }
        return self._recall_relations(ids, relations_limit)

    def recall_theme(self, name: str, *, entries_limit: int = RECALL_ENTRIES,
                     relations_limit: int = RECALL_RELATIONS) -> list[Recall]:
        """The entries and relations of a theme: what is filed under it, newest first."""
        in_theme = {row["entity_name"] for row in self.membership() if row["theme"] == name}
        if not in_theme:
            return []
        ids = {entity.id for entity in self.entities() if entity.name in in_theme}
        return self._recall_entries(names=sorted(in_theme), limit=entries_limit) + self._recall_relations(
            ids, relations_limit
        )

    def recall(self, *, themes: tuple[str, ...] | list[str] = (), entities: tuple[str, ...] | list[str] = (),
               scope: str = "", entries_limit: int = RECALL_ENTRIES,
               relations_limit: int = RECALL_RELATIONS) -> list[Recall]:
        """What the graph knows, bounded: entries first, then relations, never more than the caps.

        The caller names what it wants by theme, by entity, or by scope; nothing here
        decides what matters, and nothing here lets the result grow past the caps.
        """
        items: list[Recall] = []
        for theme in themes:
            items += self.recall_theme(theme, entries_limit=entries_limit, relations_limit=relations_limit)
        for entity in entities:
            items += self.recall_entity(entity, relations_limit=relations_limit)
        if scope:
            items += self._recall_entries(scope=scope, limit=entries_limit)
        seen: set[tuple[str, str]] = set()
        unique: list[Recall] = []
        for item in items:
            key = (item.kind, item.id or item.text)
            if key in seen:
                continue
            seen.add(key)
            unique.append(item)
        entries = [item for item in unique if item.kind == "entry"][:entries_limit]
        relations = [item for item in unique if item.kind == "relation"][:relations_limit]
        return entries + relations

    # -- semantic recall ----------------------------------------------------
    _RELATIONS = (
        "MATCH (s:Entity)-[:SUBJECT]->(r:Relation)-[:OBJECT]->(o:Entity)"
        " WHERE {where} AND NOT (r)<-[:SUPERSEDES]-(:Relation)"
        " RETURN r.id AS id, r.predicate AS predicate, r.statement AS statement, r.source AS source,"
        " s.id AS subject_id, s.name AS subject, o.id AS object_id, o.name AS object"
    )

    @staticmethod
    def _relation_recall(row: dict[str, Any]) -> Recall:
        return Recall(
            "relation",
            relation_line(str(row.get("subject", "")), str(row.get("predicate", "")),
                          str(row.get("object", "")), str(row.get("statement", ""))),
            str(row.get("source", "")),
            str(row.get("id", "")),
        )

    def _entries_by_id(self, ids: list[str]) -> dict[str, Recall]:
        """The current entries among these ids; a superseded one is dropped, not offered."""
        if not ids:
            return {}
        rows = self.client.run(
            "MATCH (m:Memory) WHERE m.id IN $ids AND NOT (m)<-[:SUPERSEDES]-(:Memory)"
            " RETURN m.id AS id, m.text AS text, m.source AS source",
            {"ids": ids},
        )
        return {
            str(row.get("id", "")): Recall("entry", str(row.get("text", "")), str(row.get("source", "")),
                                           str(row.get("id", "")))
            for row in rows
            if not str(row.get("source", "")).startswith("run:")
        }

    def _relations_by_id(self, ids: list[str]) -> dict[str, tuple[Recall, str, str]]:
        """The current relations among these ids, each with the ids of its two ends."""
        if not ids:
            return {}
        rows = self.client.run(self._RELATIONS.format(where="r.id IN $ids"), {"ids": ids})
        return {
            str(row.get("id", "")): (self._relation_recall(row), str(row.get("subject_id", "")),
                                     str(row.get("object_id", "")))
            for row in rows
        }

    def _entities_by_id(self, ids: list[str]) -> dict[str, str]:
        """The entities among these ids that no merge has absorbed, each as its indexed sentence."""
        if not ids:
            return {}
        rows = self.client.run(
            "MATCH (e:Entity) WHERE e.id IN $ids AND NOT (e)<-[:SUPERSEDES]-(:Entity)"
            " RETURN e.id AS id, e.name AS name, e.kind AS kind, coalesce(e.aliases, []) AS aliases",
            {"ids": ids},
        )
        return {
            str(row.get("id", "")): entity_text(
                str(row.get("name", "")), str(row.get("kind", "")), [str(a) for a in row.get("aliases") or []]
            )
            for row in rows
        }

    def _mentions_of(self, memory_ids: list[str]) -> dict[str, list[str]]:
        """The entities each of these entries is about."""
        if not memory_ids:
            return {}
        rows = self.client.run(
            "MATCH (m:Memory)-[:MENTIONS]->(e:Entity) WHERE m.id IN $ids"
            " RETURN m.id AS memory, e.id AS entity ORDER BY e.name",
            {"ids": memory_ids},
        )
        found: dict[str, list[str]] = {}
        for row in rows:
            found.setdefault(str(row.get("memory", "")), []).append(str(row.get("entity", "")))
        return found

    def _family(self, entity_ids: list[str]) -> list[str]:
        """A mention may still point to a predecessor rather than the surviving entity."""
        rows = self.client.run(
            "MATCH (e:Entity)-[:SUPERSEDES*0..]->(anchor:Entity)"
            " WHERE anchor.id IN $ids AND NOT (e)<-[:SUPERSEDES]-(:Entity)"
            " WITH DISTINCT e MATCH (e)-[:SUPERSEDES*0..]->(old:Entity) RETURN DISTINCT old.id AS id",
            {"ids": entity_ids},
        )
        return sorted({str(row.get("id", "")) for row in rows} | set(entity_ids))

    def _neighbours(self, anchors: list[str], entries_limit: int, relations_limit: int,
                    exclude: set[str]) -> list[Recall]:
        """Fill the remaining slots from adjacent facts, excluding direct hits and refusals."""
        if not anchors or (entries_limit <= 0 and relations_limit <= 0):
            return []
        params = {"ids": self._family(anchors), "skip": sorted(exclude)}
        lines: list[Recall] = []
        if entries_limit > 0:
            rows = self.client.run(
                "MATCH (m:Memory)-[:MENTIONS]->(e:Entity) WHERE e.id IN $ids"
                " AND NOT (m)<-[:SUPERSEDES]-(:Memory) AND NOT m.source STARTS WITH 'run:'"
                " AND NOT m.id IN $skip"
                " RETURN DISTINCT m.id AS id, m.text AS text, m.source AS source, m.ts AS ts"
                " ORDER BY ts DESC, id LIMIT $limit",
                {**params, "limit": entries_limit},
            )
            lines += [Recall("entry", row["text"], row["source"], row["id"]) for row in rows]
        if relations_limit > 0:
            rows = self.client.run(
                "MATCH (anchor:Entity)-[:SUBJECT|OBJECT]-(r:Relation) WHERE anchor.id IN $ids"
                " WITH DISTINCT r "
                + self._RELATIONS.format(where="NOT r.id IN $skip")
                + " ORDER BY r.ts DESC, r.id LIMIT $limit",
                {**params, "limit": relations_limit},
            )
            lines += [self._relation_recall(row) for row in rows]
        return lines

    def recall_named(self, query: str, semantic: SemanticRecall) -> list[Recall]:
        """Supplement semantic hits without fetching every entity, filing and relation."""
        entries = RECALL_ENTRIES - sum(line.kind == "entry" for line in semantic.lines)
        relations = RECALL_RELATIONS - sum(line.kind == "relation" for line in semantic.lines)
        if entries <= 0 and relations <= 0:
            return []
        rows = self.client.run(
            "CALL { MATCH (e:Entity) WHERE $task CONTAINS toLower(e.name)"
            " RETURN e.id AS id, e.name AS name"
            " UNION MATCH (t:Theme) WHERE $task CONTAINS toLower(t.name)"
            " MATCH (e:Entity)-[:FILED]->(f:Filing)-[:INTO]->(t)"
            " WHERE NOT (f)<-[:SUPERSEDES]-(:Filing) RETURN e.id AS id, t.name AS name }"
            " RETURN id, name ORDER BY size(name) DESC, id LIMIT $limit",
            {"task": query.lower(), "limit": RECALL_ENTRIES + RECALL_RELATIONS},
        )
        exclude = {line.id for line in semantic.lines} | semantic.rejected_ids
        anchors = [row["id"] for row in rows if row["id"] not in exclude and mentions_name(query, row["name"])]
        return self._neighbours(anchors, entries, relations, exclude)

    def recall_semantic(self, query: str, *, entries_limit: int = RECALL_ENTRIES,
                        relations_limit: int = RECALL_RELATIONS) -> SemanticRecall | None:
        """What the graph holds that is near the query in meaning, bounded, every line sourced.

        The index names the nearest nodes by id and Neo4j says what they are now: a node
        that was superseded since it was indexed is dropped here, so a stale vector costs a
        lookup and never a wrong line. The reranker then refuses what only looked close, and
        what survives is walked one hop through the graph: the relations and entries of the
        entities the hits are about. None means the index could not answer.
        """
        index = self.semantic
        if index is None:
            return None
        # Skills live in the same index (#194); this recall is about memory and the graph,
        # so it narrows rather than letting a procedure take a neighbour slot.
        hits = index.search(query, kinds=("memory", "relation", "entity"))
        if hits is None:
            return None
        if not hits:
            return SemanticRecall([])
        wanted = {kind: [hit.id for hit in hits if hit.kind == kind] for kind in ("memory", "relation", "entity")}
        entries = self._entries_by_id(wanted["memory"])
        relations = self._relations_by_id(wanted["relation"])
        entities = self._entities_by_id(wanted["entity"])

        # Candidates in the order the vectors gave, minus what the graph no longer holds.
        pool: list[tuple[str, str, str]] = []
        for hit in hits:
            if hit.kind == "memory" and hit.id in entries:
                pool.append((hit.kind, hit.id, entries[hit.id].text))
            elif hit.kind == "relation" and hit.id in relations:
                pool.append((hit.kind, hit.id, relations[hit.id][0].text))
            elif hit.kind == "entity" and hit.id in entities:
                pool.append((hit.kind, hit.id, entities[hit.id]))
        if index.reranks:
            pool = pool[:index.config.rerank_candidates]
        verdicts = index.judge(query, [text for _, _, text in pool])
        # What the reranker confirmed comes first; what it could not judge keeps the vector order.
        # A refusal removes a node unless the vectors put it among the nearest few: the reranker
        # answers yes or no, it is strict, and it turns down notes that matter indirectly (a
        # preference, the command that checks the work) which the embedding ranks first.
        protected = index.config.rerank_keep
        refused = frozenset(item[1] for item, verdict in zip(pool[protected:], verdicts[protected:], strict=True)
                            if verdict is False)
        kept = sorted(
            ((item, verdict) for item, verdict in zip(pool, verdicts, strict=True) if item[1] not in refused),
            key=lambda pair: pair[1] is not True,
        )

        mentioned = self._mentions_of([item[1] for item, _ in kept if item[0] == "memory"])
        anchors: list[str] = []
        for (kind, id_, _), _ in kept:
            if kind == "entity":
                ends = [id_]
            elif kind == "relation":
                ends = list(relations[id_][1:])
            else:
                ends = mentioned.get(id_, [])
            anchors += [end for end in ends if end and end not in anchors and end not in refused]
        anchors = anchors[:RECALL_ANCHORS]

        found_entries = [entries[id_] for (kind, id_, _), _ in kept if kind == "memory"][:entries_limit]
        found_relations = [relations[id_][0] for (kind, id_, _), _ in kept if kind == "relation"][:relations_limit]
        direct = {line.id for line in found_entries + found_relations}
        neighbours = self._neighbours(anchors, entries_limit - len(found_entries),
                                       relations_limit - len(found_relations), direct | refused)
        return SemanticRecall(
            lines=found_entries + found_relations + neighbours,
            candidates=len(hits),
            judged=sum(1 for verdict in verdicts if verdict is not None),
            rejected_ids=refused,
            expanded=len(neighbours),
        )

    # -- indexing -----------------------------------------------------------
    def index_items(self) -> tuple[list[Item], list[str]]:
        """What the vector index should hold for entities and relations, and the ids it must not.

        Current nodes are indexed; a superseded one is stale, and listing it lets a reindex
        discard a vector that an earlier, interrupted write left behind.
        """
        items: list[Item] = []
        rows = self.client.run(
            "MATCH (e:Entity) WHERE NOT (e)<-[:SUPERSEDES]-(:Entity)"
            " RETURN e.id AS id, e.name AS name, e.kind AS kind, e.scope AS scope, coalesce(e.aliases, []) AS aliases"
        )
        for row in rows:
            items.append(Item(
                str(row.get("id", "")), "entity",
                entity_text(str(row.get("name", "")), str(row.get("kind", "")),
                            [str(alias) for alias in row.get("aliases") or []]),
                str(row.get("scope", "") or ""),
            ))
        for row in self.client.run(self._RELATIONS.format(where="true")):
            items.append(Item(
                str(row.get("id", "")), "relation",
                relation_line(str(row.get("subject", "")), str(row.get("predicate", "")).replace("_", " "),
                              str(row.get("object", "")), str(row.get("statement", ""))),
            ))
        stale = [
            str(row.get("id", ""))
            for query in (
                "MATCH (e:Entity) WHERE (e)<-[:SUPERSEDES]-(:Entity) RETURN e.id AS id",
                "MATCH (r:Relation) WHERE (r)<-[:SUPERSEDES]-(:Relation) RETURN r.id AS id",
            )
            for row in self.client.run(query)
        ]
        return items, stale

    # -- reorganisation -----------------------------------------------------
    def current_filing(self, entity: Entity, theme: Theme | None = None) -> Filing | None:
        """The filing that still stands for this entity, in this theme when one is named."""
        current = self.current_filings()
        for filing in current:
            if filing.entity != entity.id:
                continue
            if theme is None or filing.theme == theme.id:
                return filing
        return None

    def refile(self, entity: Entity, theme: Theme, source: str) -> Filing:
        """Move an entity to another theme as a new filing that supersedes the old one.

        The previous filing stays readable, so "why was this under isolation last week"
        still has an answer.
        """
        previous = self.current_filing(entity)
        return self.file_under(entity, theme, source, supersedes=previous.id if previous else "")

    def repoint_relation(self, relation: Relation, subject: Entity, object_: Entity, source: str) -> Relation:
        """A relation whose end changed is a new relation that supersedes the old one.

        The old node keeps the ends it was written with: nothing is edited in place, and
        a reader who walks the supersession chain sees what changed and when.
        """
        if (subject.id, object_.id) == (relation.subject, relation.object):
            return relation
        return self.write_relation(
            subject, relation.predicate, relation.statement, object_, source, supersedes=relation.id
        )

    def verify(self) -> bool:
        """Every node still hashes to what it claims."""
        if not all(_digest(entity.as_dict()) == entity.sha256 for entity in self.entities()):
            return False
        if not all(_digest(theme.as_dict()) == theme.sha256 for theme in self.themes()):
            return False
        if not all(_digest(filing.as_dict()) == filing.sha256 for filing in self.filings()):
            return False
        return all(_digest(relation.as_dict()) == relation.sha256 for relation in self.relations())
