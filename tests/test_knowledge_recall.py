"""What the lead reads back from the graph: bounded, sourced, and never unbounded."""

import unittest

from orchestra.knowledge import KnowledgeGraph, Recall


def entity_row(name, kind="service", source="unit:u-1", aliases=None):
    return {
        "id": f"ent-{name}", "name": name, "kind": kind, "scope": "repository",
        "source": source, "ts": "2026-12-29T00:00:00Z", "sha256": "", "aliases": aliases or [],
    }


def relation_row(statement, subject, object_, source="unit:u-1", ts="2026-12-29T00:00:00Z", id_=""):
    return {
        "id": id_ or f"rel-{statement}", "predicate": "uses", "statement": statement,
        "subject": subject, "object": object_, "source": source, "ts": ts,
        "supersedes": "", "sha256": "",
    }


class StubClient:
    """A client that answers each read from a fixed table, keyed by the shape asked for."""

    def __init__(self, *, entities=(), themes=(), relations=(), memberships=(), memories=()):
        self.entities = list(entities)
        self.themes = list(themes)
        self.relations = list(relations)
        self.memberships = list(memberships)
        self.memories = list(memories)
        self.statements: list[str] = []

    def run(self, statement, parameters=None):
        flat = " ".join(statement.split())
        self.statements.append(flat)
        parameters = parameters or {}
        if "MATCH (e:Entity) RETURN" in flat:
            return list(self.entities)
        if "MATCH (t:Theme) RETURN" in flat:
            return list(self.themes)
        if "-[:SUBJECT]->(r:Relation)-[:OBJECT]" in flat:
            return list(self.relations)
        if "-[:FILED]->(f:Filing)-[:INTO]->(t:Theme)" in flat:
            return list(self.memberships)
        if "MATCH (m:Memory)" in flat:
            rows = list(self.memories)
            if "e.name IN $names" in flat:
                rows = [row for row in rows if set(row.get("entities", [])) & set(parameters.get("names", []))]
            elif "m.scope = $scope" in flat:
                rows = [row for row in rows if row.get("scope") == parameters.get("scope")]
            rows.sort(key=lambda row: row.get("ts", ""), reverse=True)
            return rows[: int(parameters.get("limit", len(rows)))]
        return []


def memory_row(name, text, source="unit:u-1", scope="repository", ts="2026-12-29T00:00:00Z", entities=()):
    return {"id": f"mem-{name}", "text": text, "source": source, "ts": ts, "scope": scope,
            "entities": list(entities)}


class BoundedRecallTests(unittest.TestCase):
    def build(self, entries=12, relations=9):
        memories = [
            memory_row(f"e{index}", f"entry {index}", ts=f"2026-12-29T00:00:{index:02d}Z",
                       entities=["the queue"])
            for index in range(entries)
        ]
        relations = [
            relation_row(f"statement {index}", "ent-the queue", "ent-the scheduler",
                         ts=f"2026-12-29T00:01:{index:02d}Z")
            for index in range(relations)
        ]
        client = StubClient(
            entities=[entity_row("the queue"), entity_row("the scheduler")],
            themes=[{"id": "thm-isolation", "name": "isolation", "source": "unit:u-1",
                     "ts": "2026-12-29T00:00:00Z", "sha256": ""}],
            relations=relations,
            memberships=[
                {"filing": "fil-1", "entity": "ent-the queue", "entity_name": "the queue",
                 "theme": "isolation"},
            ],
            memories=memories,
        )
        return KnowledgeGraph(client), client

    def test_what_enters_the_prompt_is_capped(self):
        graph, _ = self.build()
        items = graph.recall(themes=["isolation"], entries_limit=3, relations_limit=2)
        self.assertEqual(len([item for item in items if item.kind == "entry"]), 3)
        self.assertEqual(len([item for item in items if item.kind == "relation"]), 2)

    def test_every_line_carries_its_source(self):
        graph, _ = self.build()
        for item in graph.recall(themes=["isolation"], entries_limit=4, relations_limit=4):
            self.assertTrue(item.source)
            self.assertIn(f"(source: {item.source})", item.line())

    def test_an_entity_recall_is_one_hop_out(self):
        graph, _ = self.build()
        items = graph.recall_entity("the queue")
        self.assertTrue(items)
        self.assertTrue(all(item.kind == "relation" for item in items))

    def test_an_entity_recall_follows_the_aliases_a_merge_left(self):
        client = StubClient(
            entities=[entity_row("the queue", aliases=["queue"]),
                      entity_row("the scheduler")],
            relations=[relation_row("the queue hands work to the scheduler",
                                    "ent-the queue", "ent-the scheduler")],
        )
        items = KnowledgeGraph(client).recall_entity("queue")
        self.assertEqual([item.text for item in items],
                         ["the queue uses the scheduler: the queue hands work to the scheduler"])

    def test_a_scope_recall_asks_for_current_entries_only(self):
        graph, client = self.build()
        items = graph.recall(scope="repository", entries_limit=5)
        self.assertTrue(items)
        statement = [line for line in client.statements if "m.scope = $scope" in line][0]
        self.assertIn("NOT (m)<-[:SUPERSEDES]-(:Memory)", statement)

    def test_the_same_line_is_not_injected_twice(self):
        graph, _ = self.build()
        items = graph.recall(themes=["isolation"], entities=["the queue"], entries_limit=6,
                            relations_limit=6)
        keys = [(item.kind, item.id) for item in items]
        self.assertEqual(len(keys), len(set(keys)))

    def test_a_recall_returns_the_same_shape_with_nothing_to_say(self):
        graph = KnowledgeGraph(StubClient())
        self.assertEqual(graph.recall(themes=["nothing"], entities=["nobody"], scope="repository"), [])

    def test_a_line_reads_as_one_sentence_with_its_source(self):
        line = Recall("relation", "the queue uses the scheduler", "unit:u-1", "rel-1").line()
        self.assertEqual(line, "- [relation] the queue uses the scheduler (source: unit:u-1)")


if __name__ == "__main__":
    unittest.main()
