"""The knowledge graph: what it refuses, what it writes, and what it can read back."""

import os
import unittest

from orchestra.knowledge import (
    KINDS,
    PREDICATES,
    Entity,
    KnowledgeError,
    KnowledgeGraph,
    SemanticRecall,
    check_entity,
    check_relation,
)
from orchestra.neo4j_store import client_from_env

CONFIGURED = client_from_env(dict(os.environ)) is not None


class RecordingClient:
    """A client that records statements instead of sending them."""

    def __init__(self, rows=None):
        self.statements: list[tuple[str, dict]] = []
        self.rows = rows or []

    def run(self, statement, parameters=None):
        self.statements.append((" ".join(statement.split()), dict(parameters or {})))
        return list(self.rows)


class ValidationTests(unittest.TestCase):
    def test_an_unknown_kind_is_refused(self):
        with self.assertRaises(KnowledgeError):
            check_entity("queue", "thingamajig", "unit:u-1", None)

    def test_every_declared_kind_is_accepted(self):
        for kind in KINDS:
            check_entity("queue", kind, "unit:u-1", None)

    def test_an_entity_without_a_source_is_refused(self):
        with self.assertRaises(KnowledgeError):
            check_entity("queue", "service", "   ", None)

    def test_an_unknown_predicate_is_refused(self):
        with self.assertRaises(KnowledgeError):
            check_relation("kind_of_likes", "the queue uses the scheduler", "unit:u-1", None)

    def test_every_declared_predicate_is_accepted(self):
        for predicate in PREDICATES:
            check_relation(predicate, "something true", "unit:u-1", None)

    def test_a_relation_must_say_something(self):
        with self.assertRaises(KnowledgeError):
            check_relation("uses", "   ", "unit:u-1", None)

    def test_a_relation_without_a_source_is_refused(self):
        with self.assertRaises(KnowledgeError):
            check_relation("uses", "the queue uses the scheduler", "", None)


class WriteShapeTests(unittest.TestCase):
    def setUp(self):
        self.client = RecordingClient()
        self.graph = KnowledgeGraph(self.client)

    def test_a_relation_is_a_node_joined_to_both_ends(self):
        subject = self.graph.write_entity("the queue", "service", "repository", "unit:u-1")
        object_ = self.graph.write_entity("the scheduler", "service", "repository", "unit:u-2")
        relation = self.graph.write_relation(
            subject, "uses", "the queue hands work to the scheduler", object_, "unit:u-1"
        )
        statements = [statement for statement, _ in self.client.statements]
        self.assertTrue(any("MERGE (r:Relation" in statement for statement in statements))
        self.assertTrue(any("[:SUBJECT]->(r)" in statement for statement in statements))
        self.assertTrue(any("(r)-[:OBJECT]->" in statement for statement in statements))
        self.assertEqual(relation.subject, subject.id)
        self.assertEqual(relation.object, object_.id)

    def test_the_filter_comes_before_the_projection(self):
        # Cypher rejects a WHERE after RETURN, and only a real database says so: this
        # keeps the clause order honest without one.
        self.graph.relations("ent-1")
        statement = [text for text, _ in self.client.statements][-1]
        self.assertLess(statement.index("WHERE"), statement.index("RETURN"))
        self.assertLess(statement.index("RETURN"), statement.index("ORDER BY"))

    def test_a_correction_adds_the_supersedes_edge(self):
        subject = self.graph.write_entity("the queue", "service", "repository", "unit:u-1")
        object_ = self.graph.write_entity("the scheduler", "service", "repository", "unit:u-2")
        first = self.graph.write_relation(
            subject, "uses", "the queue uses the scheduler", object_, "unit:u-1"
        )
        self.graph.write_relation(
            subject, "uses", "the queue and the scheduler use each other", object_, "unit:u-2",
            supersedes=first.id,
        )
        statements = [statement for statement, _ in self.client.statements]
        self.assertTrue(any("[:SUPERSEDES]->(old)" in statement for statement in statements))

    def test_linking_an_entry_to_an_entity_is_a_sourced_mentions_edge(self):
        entity = self.graph.write_entity("the queue", "service", "repository", "unit:u-1")
        linked = self.graph.link("mem-abcdef123456", entity, "lead:run-1")
        statement, parameters = self.client.statements[-1]
        self.assertIn("MERGE (m)-[r:MENTIONS]->(e)", statement)
        self.assertEqual(parameters["source"], "lead:run-1")
        # The recording client returns no row, as a database does when the entry is not there.
        self.assertFalse(linked)

    def test_a_theme_is_joined_to_its_entities(self):
        entity = self.graph.write_entity("the queue", "service", "repository", "unit:u-1")
        theme = self.graph.write_theme("isolation", "unit:u-1")
        self.graph.file_under(entity, theme, "unit:u-1")
        statements = [statement for statement, _ in self.client.statements]
        self.assertTrue(any("[:FILED]->" in statement for statement in statements))
        self.assertTrue(any("[:INTO]->" in statement for statement in statements))

    def test_a_merge_supersedes_each_duplicate(self):
        first = self.graph.write_entity("the queue", "service", "repository", "unit:u-1")
        second = self.graph.write_entity("queue", "service", "repository", "unit:u-2")
        survivor = self.graph.merge_entities("the queue", "service", "repository", [first, second], "lead:run-1")
        self.assertEqual(sorted(survivor.aliases), ["queue", "the queue"])
        supersedes = [
            parameters for statement, parameters in self.client.statements if "[:SUPERSEDES]->(old)" in statement
        ]
        self.assertEqual(len(supersedes), 2)

    def test_a_merge_without_duplicates_is_refused(self):
        with self.assertRaises(KnowledgeError):
            self.graph.merge_entities("the queue", "service", "repository", [], "lead:run-1")

    def test_the_digest_changes_when_the_statement_changes(self):
        subject = Entity("ent-1", "the queue", "service", "repository", "unit:u-1", "2026-12-29T00:00:00Z")
        object_ = Entity("ent-2", "the scheduler", "service", "repository", "unit:u-1", "2026-12-29T00:00:00Z")
        first = self.graph.write_relation(subject, "uses", "one", object_, "unit:u-1")
        second = self.graph.write_relation(subject, "uses", "two", object_, "unit:u-1")
        self.assertNotEqual(first.sha256, second.sha256)


@unittest.skipUnless(CONFIGURED, "no Neo4j configured (ORCH_NEO4J_URL / ORCH_NEO4J_PASSWORD)")
class GraphTests(unittest.TestCase):
    def setUp(self):
        client = client_from_env(dict(os.environ))
        assert client is not None
        client.run("MATCH (n) WHERE n:Entity OR n:Theme OR n:Relation DETACH DELETE n")
        self.client = client
        self.graph = KnowledgeGraph(client)
        self.queue = self.graph.write_entity("the queue", "service", "repository", "unit:u-1")
        self.scheduler = self.graph.write_entity("the scheduler", "service", "repository", "unit:u-1")

    def test_entities_come_back_with_their_kind_and_source(self):
        names = {entity.name: entity for entity in self.graph.entities()}
        self.assertIn("the queue", names)
        self.assertEqual(names["the queue"].kind, "service")
        self.assertEqual(names["the queue"].source, "unit:u-1")

    def test_a_relation_comes_back_with_its_ends_and_statement(self):
        relation = self.graph.write_relation(
            self.queue, "uses", "the queue hands work to the scheduler", self.scheduler, "unit:u-1"
        )
        found = [item for item in self.graph.relations(self.queue.id) if item.id == relation.id]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].statement, "the queue hands work to the scheduler")
        self.assertEqual(found[0].subject, self.queue.id)
        self.assertEqual(found[0].object, self.scheduler.id)

    def test_a_correction_supersedes_and_the_old_relation_stays(self):
        first = self.graph.write_relation(
            self.queue, "uses", "the queue uses the scheduler", self.scheduler, "unit:u-1"
        )
        second = self.graph.write_relation(
            self.queue, "uses", "the queue and the scheduler use each other", self.scheduler, "unit:u-2",
            supersedes=first.id,
        )
        current = [relation.id for relation in self.graph.current_relations()]
        self.assertEqual(current, [second.id])
        self.assertEqual(len(self.graph.relations()), 2)

    def test_an_entry_can_be_linked_to_an_entity(self):
        from orchestra.memory import Neo4jLongTerm

        memory = Neo4jLongTerm(self.client)
        entry = memory.write("repository", "the queue is the only channel", "unit:u-1")
        self.assertEqual(self.graph.link_status(entry.id, self.queue, "lead:run-1"), (True, True))
        self.assertTrue(self.graph.link(entry.id, self.queue, "lead:run-2"))  # linking twice is one edge
        self.assertEqual(self.graph.link_status(entry.id, self.queue, "lead:run-3"), (True, False))
        self.assertEqual(self.graph.entities_of(entry.id), ["the queue"])
        self.assertEqual(
            [row for row in self.graph.mentions() if row["memory"] == entry.id],
            [{"memory": entry.id, "entity": self.queue.id, "entity_name": "the queue", "kind": "service"}],
        )
        self.assertFalse(self.graph.link("mem-not-written", self.queue, "lead:run-1"))

    def test_a_re_filing_supersedes_the_previous_one(self):
        theme = self.graph.write_theme("isolation", "unit:u-1")
        other = self.graph.write_theme("queueing", "unit:u-1")
        first = self.graph.file_under(self.queue, theme, "unit:u-1")
        self.graph.file_under(self.queue, other, "unit:u-2", supersedes=first.id)
        self.assertEqual(self.graph.themes_of(self.queue), ["queueing"])
        self.assertEqual(len(self.graph.filings()), 2)
        self.assertEqual(len(self.graph.current_filings()), 1)

    def test_named_supplement_follows_merges_and_never_brings_back_a_refused_fact(self):
        from orchestra.memory import Neo4jLongTerm

        memory = Neo4jLongTerm(self.client)
        entry = memory.write("repository", "the queue is bounded", "unit:1")
        self.graph.link(entry.id, self.queue)
        survivor = self.graph.merge_entities("task queue", "service", "repository", [self.queue], "lead:1")
        relation = self.graph.write_relation(survivor, "uses", "queue feeds scheduler", self.scheduler, "unit:2")
        theme = self.graph.write_theme("isolation", "unit:2")
        self.graph.file_under(survivor, theme, "unit:2")
        found = self.graph.recall_named("check the queue", SemanticRecall([]))
        self.assertCountEqual([line.id for line in found], [entry.id, relation.id])
        result = SemanticRecall([], rejected_ids=frozenset({entry.id}))
        self.assertEqual([line.id for line in self.graph.recall_named("Isolation rules", result)], [relation.id])
        self.assertEqual(self.graph.recall_named("preisolation", result), [])

    def test_a_merge_resolves_through_the_chain(self):
        duplicate = self.graph.write_entity("queue", "service", "repository", "unit:u-1")
        survivor = self.graph.merge_entities(
            "the queue", "service", "repository", [duplicate], "lead:run-1"
        )
        self.assertEqual(self.graph.resolve(duplicate.id), survivor.id)
        self.assertEqual(self.graph.resolve(survivor.id), survivor.id)

    def test_a_theme_groups_entities(self):
        theme = self.graph.write_theme("isolation", "unit:u-1")
        self.graph.file_under(self.queue, theme, "unit:u-1")
        self.assertEqual(self.graph.themes_of(self.queue), ["isolation"])

    def test_verify_notices_a_hand_edited_relation(self):
        relation = self.graph.write_relation(
            self.queue, "uses", "the queue uses the scheduler", self.scheduler, "unit:u-1"
        )
        self.assertTrue(self.graph.verify())
        self.client.run(
            "MATCH (r:Relation {id: $id}) SET r.statement = 'something else'", {"id": relation.id}
        )
        self.assertFalse(self.graph.verify())

    def test_a_theme_without_a_source_is_refused_before_the_write(self):
        with self.assertRaises(KnowledgeError):
            self.graph.write_theme("isolation", "  ")
        self.assertEqual([theme.name for theme in self.graph.themes()], [])


if __name__ == "__main__":
    unittest.main()
