"""Reorganisation: the graph is curated, and nothing is erased on the way.

The graph tests run against a real database when one is configured, because the thing
under test is the Cypher: a stub would prove the HTTP client and nothing about the
statements. They skip cleanly without one, and the shape tests run everywhere.
"""

import os
import re
import unittest
from pathlib import Path

from orchestra.knowledge import KnowledgeGraph
from orchestra.neo4j_store import client_from_env

CONFIGURED = client_from_env(dict(os.environ)) is not None

KNOWLEDGE_SOURCE = Path(__file__).resolve().parent.parent / "src" / "orchestra" / "knowledge.py"


class RecordingClient:
    def __init__(self):
        self.statements: list[tuple[str, dict]] = []

    def run(self, statement, parameters=None):
        self.statements.append((" ".join(statement.split()), dict(parameters or {})))
        return []


class ShapeTests(unittest.TestCase):
    """What the module sends, without a database."""

    def setUp(self):
        self.client = RecordingClient()
        self.graph = KnowledgeGraph(self.client)

    def test_a_re_filing_supersedes_the_previous_filing(self):
        from orchestra.knowledge import Entity, Theme

        entity = Entity("ent-1", "the queue", "service", "repository", "unit:u-1", "2026-12-29T00:00:00Z")
        theme = Theme("thm-1", "queueing", "unit:u-1", "2026-12-29T00:00:00Z")
        self.graph.refile(entity, theme, "curator:lead:run-1")
        # No previous filing exists in this fake, so nothing supersedes yet: the point
        # here is that a filing is written, and the database test covers the chain.
        self.assertTrue(any("[:FILED]->" in statement for statement, _ in self.client.statements))

    def test_a_re_point_writes_a_new_relation_that_supersedes_the_old_one(self):
        from orchestra.knowledge import Entity, Relation

        old = Relation("rel-1", "uses", "the queue uses the scheduler", "ent-1", "ent-2", "unit:u-1",
                       "2026-12-29T00:00:00Z")
        subject = Entity("ent-1", "the queue", "service", "repository", "unit:u-1", "2026-12-29T00:00:00Z")
        moved = Entity("ent-3", "the worker pool", "service", "repository", "unit:u-2", "2026-12-29T00:00:00Z")
        relation = self.graph.repoint_relation(old, subject, moved, "curator:lead:run-1")
        self.assertNotEqual(relation.id, old.id)
        self.assertEqual(relation.supersedes, old.id)
        self.assertEqual(relation.object, "ent-3")
        self.assertEqual(old.object, "ent-2")  # the old node keeps the ends it was written with

    def test_a_re_point_that_changes_nothing_writes_nothing(self):
        from orchestra.knowledge import Entity, Relation

        old = Relation("rel-1", "uses", "the queue uses the scheduler", "ent-1", "ent-2", "unit:u-1",
                       "2026-12-29T00:00:00Z")
        subject = Entity("ent-1", "the queue", "service", "repository", "unit:u-1", "2026-12-29T00:00:00Z")
        object_ = Entity("ent-2", "the scheduler", "service", "repository", "unit:u-1", "2026-12-29T00:00:00Z")
        self.assertIs(self.graph.repoint_relation(old, subject, object_, "curator:lead:run-1"), old)
        self.assertEqual(self.client.statements, [])


class NoDeleteTests(unittest.TestCase):
    def test_the_knowledge_module_contains_no_delete_clause(self):
        text = KNOWLEDGE_SOURCE.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"\bDETACH\s+DELETE\b|\bDELETE\b", text, re.IGNORECASE))
        self.assertIsNone(re.search(r"\bREMOVE\b", text, re.IGNORECASE))
        # Nothing is rewritten in place either: a correction is a new node.
        self.assertIsNone(re.search(r"\bSET\s+\w+\s*=\s*\$supersedes", text, re.IGNORECASE))


@unittest.skipUnless(CONFIGURED, "no Neo4j configured (ORCH_NEO4J_URL / ORCH_NEO4J_PASSWORD)")
class GraphReorganisationTests(unittest.TestCase):
    def setUp(self):
        client = client_from_env(dict(os.environ))
        assert client is not None
        client.run("MATCH (n) WHERE n:Entity OR n:Theme OR n:Relation OR n:Filing OR n:Memory DETACH DELETE n")
        self.client = client
        self.graph = KnowledgeGraph(client)
        self.queue = self.graph.write_entity("the queue", "service", "repository", "unit:u-1")
        self.scheduler = self.graph.write_entity("the scheduler", "service", "repository", "unit:u-1")

    def test_a_re_filing_supersedes_and_the_previous_one_stays_readable(self):
        isolation = self.graph.write_theme("isolation", "unit:u-1")
        queueing = self.graph.write_theme("queueing", "unit:u-1")
        first = self.graph.file_under(self.queue, isolation, "unit:u-1")
        second = self.graph.refile(self.queue, queueing, "curator:lead:run-1")
        self.assertEqual(second.supersedes, first.id)
        self.assertEqual(self.graph.themes_of(self.queue), ["queueing"])
        self.assertEqual(len(self.graph.filings()), 2)
        self.assertEqual(len(self.graph.current_filings()), 1)
        kept = [filing for filing in self.graph.filings() if filing.id == first.id][0]
        self.assertEqual(kept.theme, isolation.id)

    def test_a_merge_keeps_both_readable_and_a_relation_still_resolves(self):
        duplicate = self.graph.write_entity("queue", "service", "repository", "unit:u-2")
        relation = self.graph.write_relation(
            duplicate, "uses", "the queue hands work to the scheduler", self.scheduler, "unit:u-2"
        )
        survivor = self.graph.merge_entities(
            "the queue", "service", "repository", [duplicate], "curator:lead:run-1"
        )
        self.assertIn("queue", survivor.aliases)
        self.assertEqual(self.graph.resolve(duplicate.id), survivor.id)
        # The relation keeps the end it was written with, and the merge chain answers
        # under the surviving name.
        self.assertEqual([item.id for item in self.graph.current_relations()], [relation.id])
        self.assertEqual(self.graph.resolve(relation.subject), survivor.id)
        self.assertEqual(len([entity for entity in self.graph.entities() if entity.name == "queue"]), 1)

    def test_a_re_pointed_relation_supersedes_the_old_one_whose_ends_are_unchanged(self):
        pool = self.graph.write_entity("the worker pool", "service", "repository", "unit:u-2")
        first = self.graph.write_relation(
            self.queue, "uses", "the queue hands work to the scheduler", self.scheduler, "unit:u-1"
        )
        second = self.graph.repoint_relation(first, self.queue, pool, "curator:lead:run-1")
        current = self.graph.current_relations()
        self.assertEqual([relation.id for relation in current], [second.id])
        self.assertEqual(second.supersedes, first.id)
        old = [relation for relation in self.graph.relations() if relation.id == first.id][0]
        self.assertEqual(old.object, self.scheduler.id)
        self.assertTrue(self.graph.verify())

    def test_a_merged_graph_still_verifies(self):
        duplicate = self.graph.write_entity("queue", "service", "repository", "unit:u-2")
        theme = self.graph.write_theme("queueing", "unit:u-1")
        self.graph.file_under(duplicate, theme, "unit:u-1")
        self.graph.merge_entities("the queue", "service", "repository", [duplicate], "curator:lead:run-1")
        self.assertTrue(self.graph.verify())


if __name__ == "__main__":
    unittest.main()
