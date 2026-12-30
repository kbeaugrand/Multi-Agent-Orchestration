"""The console's memory page: what it shows, and that it only ever reads."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from orchestra.neo4j_store import client_from_env
from orchestra.web import Console

CONFIGURED = client_from_env(dict(os.environ)) is not None


class ReadOnlyTest(unittest.TestCase):
    def test_the_console_sends_no_write_statement(self):
        text = Path("src/orchestra/web.py").read_text(encoding="utf-8")
        for verb in ("MERGE ", "CREATE ", "DELETE ", "DETACH ", "REMOVE ", " SET "):
            self.assertNotIn(verb, text, f"the console must not send {verb.strip()}")


class NoDatabaseTest(unittest.TestCase):
    def test_without_a_database_the_page_says_so(self):
        # The CI memory job configures a database, so this case removes the two
        # variables rather than relying on them being absent.
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in ("ORCH_NEO4J_URL", "ORCH_NEO4J_PASSWORD"):
                os.environ.pop(key, None)
            with TemporaryDirectory() as folder:
                console = Console(Path(folder))
                page = console.page_memory()
                self.assertIn("No memory database is configured", page.body)
                self.assertEqual(page.active, "memory")

    def test_an_unreachable_database_says_so_instead_of_showing_nothing(self):
        previous = {key: os.environ.get(key) for key in ("ORCH_NEO4J_URL", "ORCH_NEO4J_PASSWORD")}
        os.environ["ORCH_NEO4J_URL"] = "http://127.0.0.1:1"
        os.environ["ORCH_NEO4J_PASSWORD"] = "stub-pass"  # noqa: S105 - a test fixture, not a secret
        try:
            with TemporaryDirectory() as folder:
                page = Console(Path(folder)).page_memory()
                self.assertIn("unreachable", page.body)
                self.assertNotIn("<table>", page.body)
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


class MentionDrawingTest(unittest.TestCase):
    def test_two_entries_about_one_entity_meet_at_one_node(self):
        entries = [SimpleNamespace(id=f"mem-{name}", scope="person", supersedes="") for name in ("a", "b")]
        mentions = [
            {"memory": entry.id, "entity": "ent-k", "entity_name": "Kevin BEAUGRAND", "kind": "person"}
            for entry in entries
        ]
        with TemporaryDirectory() as folder:
            svg = Console(Path(folder))._memory_graph_svg(entries, entries, mentions)  # noqa: SLF001
        self.assertEqual(svg.count("<title>Kevin BEAUGRAND</title>"), 1)
        self.assertIn("<title>mem-a mentions Kevin BEAUGRAND</title>", svg)
        self.assertIn("<title>mem-b mentions Kevin BEAUGRAND</title>", svg)


@unittest.skipUnless(CONFIGURED, "no Neo4j configured (ORCH_NEO4J_URL / ORCH_NEO4J_PASSWORD)")
class MemoryPageTest(unittest.TestCase):
    def setUp(self):
        from orchestra.memory import Neo4jLongTerm

        client = client_from_env(dict(os.environ))
        assert client is not None
        client.run("MATCH (m:Memory) DETACH DELETE m")
        self.memory = Neo4jLongTerm(client)
        self._tmp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.console = Console(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_entries_carry_their_source_and_state(self):
        first = self.memory.write("repository", "the queue is the only channel", "unit:u-1")
        second = self.memory.write("repository", "the queue and the scheduler", "unit:u-2", supersedes=first.id)
        page = self.console.page_memory()
        self.assertIn(first.id, page.body)
        self.assertIn(second.id, page.body)
        self.assertIn("unit:u-1", page.body)
        self.assertIn("superseded", page.body)
        self.assertIn("current", page.body)

    def test_a_correction_chain_is_visible(self):
        first = self.memory.write("decision", "keep the demo small", "unit:u-1")
        second = self.memory.write("decision", "keep it small, but real", "unit:u-2", supersedes=first.id)
        page = self.console.page_memory()
        self.assertIn("Correction chains", page.body)
        self.assertIn(first.id, page.body)
        self.assertIn(second.id, page.body)
        self.assertIn("&rarr;", page.body)

    def test_the_graph_is_inline_svg_with_no_script_or_external_asset(self):
        first = self.memory.write("repository", "one", "unit:u-1")
        self.memory.write("repository", "two", "unit:u-2", supersedes=first.id)
        body = self.console.page_memory().body
        self.assertIn("<svg", body)
        self.assertIn("<line", body)
        self.assertNotIn("<script", body)
        self.assertNotIn("http://", body)
        self.assertNotIn("https://", body)

    def test_verify_failure_is_visible(self):
        entry = self.memory.write("repository", "the queue is the only channel", "unit:u-1")
        self.memory.client.run("MATCH (m:Memory {id: $id}) SET m.text = 'edited by hand'", {"id": entry.id})
        page = self.console.page_memory()
        self.assertIn("verify failed", page.body)

    def test_the_knowledge_sections_appear_when_the_graph_has_content(self):
        from orchestra.knowledge import KnowledgeGraph

        graph = KnowledgeGraph(self.memory.client)
        queue = graph.write_entity("the queue", "service", "repository", "unit:u-1")
        scheduler = graph.write_entity("the scheduler", "service", "repository", "unit:u-1")
        theme = graph.write_theme("isolation", "unit:u-1")
        graph.file_under(queue, theme, "unit:u-1")
        graph.write_relation(
            queue, "uses", "the queue hands work to the scheduler", scheduler, "unit:u-1"
        )
        body = self.console.page_memory().body
        self.assertIn("Themes", body)
        self.assertIn("Entities", body)
        self.assertIn("Relations", body)
        self.assertIn("the queue hands work to the scheduler", body)
        self.assertIn("Knowledge graph", body)
        self.assertIn("isolation", body)

    def test_an_empty_store_says_nothing_is_remembered(self):
        page = self.console.page_memory()
        self.assertIn("nothing remembered yet", page.body)

    def test_an_entry_shows_the_entities_it_mentions(self):
        from orchestra.knowledge import KnowledgeGraph

        graph = KnowledgeGraph(self.memory.client)
        person = graph.write_entity("Kevin BEAUGRAND", "person", "person", "lead:chat-1")
        entry = self.memory.write("person", "Kevin BEAUGRAND uses the console.", "lead:chat-1")
        graph.link(entry.id, person, "lead:chat-1")
        body = self.console.page_memory().body
        self.assertIn("<th>about</th>", body)
        self.assertIn("<td>Kevin BEAUGRAND uses the console.</td><td>Kevin BEAUGRAND</td>", body)
        self.assertIn(f"<title>{entry.id} mentions Kevin BEAUGRAND</title>", body)


if __name__ == "__main__":
    unittest.main()
