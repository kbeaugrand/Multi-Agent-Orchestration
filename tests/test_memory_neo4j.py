"""The Neo4j backend, against a real database when one is configured.

These tests skip when ORCH_NEO4J_URL and ORCH_NEO4J_PASSWORD are not set, so a laptop
and the Windows job run without a database. The CI job that starts Neo4j sets both,
which is where the graph itself is exercised.
"""

import os
import unittest

from orchestra.memory import MemoryError_, Neo4jLongTerm, open_long_term
from orchestra.neo4j_store import client_from_env

CONFIGURED = client_from_env(dict(os.environ)) is not None


@unittest.skipUnless(CONFIGURED, "no Neo4j configured (ORCH_NEO4J_URL / ORCH_NEO4J_PASSWORD)")
class Neo4jMemoryTests(unittest.TestCase):
    def setUp(self):
        client = client_from_env(dict(os.environ))
        assert client is not None
        client.run("MATCH (m:Memory) DETACH DELETE m")
        self.memory = Neo4jLongTerm(client)

    def test_an_entry_is_a_node_with_its_digest(self):
        entry = self.memory.write("repository", "the queue is the only channel", "unit:u-1")
        rows = self.memory.client.run(
            "MATCH (m:Memory {id: $id}) RETURN m.scope AS scope, m.source AS source, m.sha256 AS sha256",
            {"id": entry.id},
        )
        self.assertEqual(rows[0]["scope"], "repository")
        self.assertEqual(rows[0]["source"], "unit:u-1")
        self.assertEqual(rows[0]["sha256"], entry.sha256)

    def test_a_correction_supersedes_and_the_old_entry_stays_readable(self):
        first = self.memory.write("repository", "the queue is the only channel", "unit:u-1")
        second = self.memory.write("repository", "the queue and the scheduler", "unit:u-2", supersedes=first.id)
        current = [entry.id for entry in self.memory.current()]
        self.assertEqual(current, [second.id])
        chain = [entry.id for entry in self.memory.history(second.id)]
        self.assertEqual(chain, [first.id, second.id])
        self.assertEqual(len(self.memory.entries()), 2)

    def test_supersession_is_an_edge_not_only_a_field(self):
        first = self.memory.write("decision", "keep the demo small", "unit:u-1")
        second = self.memory.write("decision", "keep the demo small, but real", "unit:u-2", supersedes=first.id)
        rows = self.memory.client.run(
            "MATCH (new:Memory {id: $new})-[:SUPERSEDES]->(old:Memory {id: $old}) RETURN count(*) AS n",
            {"new": second.id, "old": first.id},
        )
        self.assertEqual(rows[0]["n"], 1)

    def test_an_entry_without_a_source_is_refused_before_the_write(self):
        with self.assertRaises(MemoryError_):
            self.memory.write("repository", "something", "   ")
        self.assertEqual(self.memory.entries(), [])

    def test_an_unknown_scope_is_refused(self):
        with self.assertRaises(MemoryError_):
            self.memory.write("nonsense", "something", "unit:u-1")

    def test_superseding_something_that_does_not_exist_is_refused(self):
        with self.assertRaises(MemoryError_):
            self.memory.write("repository", "something", "unit:u-1", supersedes="mem-000000000000")

    def test_verify_notices_a_hand_edited_node(self):
        entry = self.memory.write("repository", "the queue is the only channel", "unit:u-1")
        self.assertTrue(self.memory.verify())
        self.memory.client.run("MATCH (m:Memory {id: $id}) SET m.text = 'something else'", {"id": entry.id})
        self.assertFalse(self.memory.verify())

    def test_the_scope_filter_reads_only_that_scope(self):
        self.memory.write("repository", "one", "unit:u-1")
        self.memory.write("person", "two", "unit:u-2")
        self.assertEqual([entry.scope for entry in self.memory.current("person")], ["person"])

    def test_recent_facts_and_backfill_exclude_superseded_entries_and_run_summaries(self):
        old = self.memory.write("decision", "old", "unit:1")
        new = self.memory.write("decision", "new", "unit:2", supersedes=old.id)
        summary = self.memory.write("task", "finished", "run:1")
        count, ids, recent = self.memory.recent(1)
        self.assertEqual(count, 2)
        self.assertCountEqual(ids, [new.id, summary.id])
        self.assertEqual(recent, [new])
        items, stale = self.memory.index_items()
        self.assertEqual([item.id for item in items], [new.id])
        self.assertCountEqual(stale, [old.id, summary.id])


class BackendChoiceTests(unittest.TestCase):
    def test_no_database_configured_means_the_file_store(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from orchestra.memory import LongTerm

        with TemporaryDirectory() as folder:
            store = open_long_term(Path(folder), None, {})
            self.assertIsInstance(store, LongTerm)

    def test_a_configured_database_means_the_graph(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as folder:
            store = open_long_term(
                Path(folder), None, {"ORCH_NEO4J_URL": "http://127.0.0.1:1", "ORCH_NEO4J_PASSWORD": "stub-pass"}
            )
            self.assertIsInstance(store, Neo4jLongTerm)


if __name__ == "__main__":
    unittest.main()
