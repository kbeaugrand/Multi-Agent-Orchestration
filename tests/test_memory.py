"""Short-term dies with the run; long-term is sourced, append-only and secret-free."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from orchestra.memory import LongTerm, MemoryError_, ShortTerm
from orchestra.vault import Vault


class ShortTermTest(unittest.TestCase):
    def test_a_fact_is_kept_and_recalled(self) -> None:
        memory = ShortTerm()
        memory.remember("modules", "three files")
        memory.note("the second one is generated")
        self.assertEqual(memory.recall("modules"), "three files")
        self.assertEqual(memory.summary()["notes"], ["the second one is generated"])

    def test_it_does_not_survive_the_object(self) -> None:
        memory = ShortTerm()
        memory.remember("x", "y")
        self.assertIsNone(ShortTerm().recall("x"))


class LongTermTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Path(self._tmp.name) / "memory"
        self.vault_path = Path(self._tmp.name) / "vault.env"
        self.vault_path.write_text("PORTAL_PASSWORD=hunter2-not-a-real-one # portal\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_an_entry_keeps_its_source_and_its_hash(self) -> None:
        store = LongTerm(self.store)
        entry = store.write("repository", "the sample repo has three modules", source="run:r1")
        self.assertEqual(entry.source, "run:r1")
        self.assertTrue(store.verify())
        self.assertEqual(store.current()[0].id, entry.id)

    def test_an_entry_without_a_source_is_refused(self) -> None:
        store = LongTerm(self.store)
        with self.assertRaises(MemoryError_):
            store.write("repository", "a fact from nowhere", source="  ")

    def test_an_unknown_scope_is_refused(self) -> None:
        with self.assertRaises(MemoryError_):
            LongTerm(self.store).write("gossip", "something", source="run:r1")

    def test_a_correction_supersedes_without_deleting(self) -> None:
        store = LongTerm(self.store)
        first = store.write("repository", "there are two modules", source="run:r1")
        second = store.write("repository", "there are three modules", source="run:r2", supersedes=first.id)
        self.assertEqual([entry.id for entry in store.current()], [second.id])
        trail = store.history(second.id)
        self.assertEqual([entry.id for entry in trail], [first.id, second.id])
        self.assertIn("two modules", trail[0].text)

    def test_superseding_an_entry_that_does_not_exist_is_refused(self) -> None:
        with self.assertRaises(MemoryError_):
            LongTerm(self.store).write("task", "x", source="run:r1", supersedes="mem-000000000000")

    def test_a_vault_value_is_refused(self) -> None:
        store = LongTerm(self.store, Vault(self.vault_path))
        with self.assertRaises(MemoryError_) as caught:
            store.write("person", "the portal password is hunter2-not-a-real-one", source="run:r1")
        self.assertIn("PORTAL_PASSWORD", str(caught.exception))
        self.assertFalse(store.path.exists())

    def test_the_file_is_append_only_json_lines(self) -> None:
        store = LongTerm(self.store)
        store.write("task", "one", source="run:r1")
        store.write("task", "two", source="run:r2")
        lines = [json.loads(line) for line in store.path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([line["text"] for line in lines], ["one", "two"])

    def test_a_tampered_entry_does_not_verify(self) -> None:
        store = LongTerm(self.store)
        store.write("task", "the original text", source="run:r1")
        raw = json.loads(store.path.read_text(encoding="utf-8").strip())
        raw["text"] = "something else"
        store.path.write_text(json.dumps(raw) + "\n", encoding="utf-8")
        self.assertFalse(store.verify())

    def test_an_empty_store_reads_as_empty(self) -> None:
        store = LongTerm(self.store)
        self.assertEqual(store.entries(), [])
        self.assertEqual(store.current("task"), [])
        self.assertTrue(store.verify())


if __name__ == "__main__":
    unittest.main()
