import sqlite3
import tempfile
import unittest
from pathlib import Path

from orchestra.catalog import GENESIS, Catalog, open_catalog


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "catalog.sqlite"
        self.catalog = Catalog(self.path)

    def tearDown(self):
        self.catalog.close()
        self._tmp.cleanup()

    def test_rows_are_chained(self):
        first = self.catalog.append(session_id="run-1", actor="lead", kind="plan", prompt="p", response="r")
        second = self.catalog.append(session_id="run-1", actor="lead", kind="note", prompt="p2", response="r2")
        self.assertEqual(first.prev_hash, GENESIS)
        self.assertEqual(second.prev_hash, first.hash)
        self.assertNotEqual(first.hash, second.hash)
        status = self.catalog.verify()
        self.assertTrue(status.intact)
        self.assertEqual(status.rows, 2)
        self.assertEqual(status.head, second.hash)

    def test_a_deleted_catalog_is_not_reported_intact(self):
        self.catalog.append(session_id="run-1", actor="lead", kind="plan", prompt="p", response="r")
        self.catalog.close()
        self.path.unlink()
        reopened = Catalog(self.path)
        try:
            status = reopened.verify()
            self.assertFalse(status.intact)
            self.assertIn("anchor", status.reason)
        finally:
            reopened.close()

    def test_update_is_refused_by_the_database(self):
        self.catalog.append(session_id="run-1", actor="lead", kind="plan", prompt="p", response="r")
        with self.assertRaises(sqlite3.DatabaseError):
            self.catalog._conn.execute("UPDATE exchanges SET response='tampered'")

    def test_delete_is_refused_by_the_database(self):
        self.catalog.append(session_id="run-1", actor="lead", kind="plan", prompt="p", response="r")
        with self.assertRaises(sqlite3.DatabaseError):
            self.catalog._conn.execute("DELETE FROM exchanges")

    def test_a_rewritten_row_breaks_the_chain(self):
        self.catalog.append(session_id="run-1", actor="lead", kind="plan", prompt="p", response="original")
        self.catalog.append(session_id="run-1", actor="lead", kind="note", prompt="p", response="second")
        # A process with filesystem access can drop the guard; the chain then notices.
        raw = sqlite3.connect(self.path, isolation_level=None)
        raw.execute("DROP TRIGGER exchanges_no_update")
        raw.execute("UPDATE exchanges SET response='rewritten' WHERE seq=1")
        raw.close()
        status = self.catalog.verify()
        self.assertFalse(status.intact)
        self.assertEqual(status.broken_at, 1)

    def test_sessions_are_projected_from_the_log(self):
        self.catalog.append(
            session_id="run-1",
            actor="orchestrator",
            kind="session_started",
            data={"task": "audit", "provider": "mock", "model_lead": "a", "model_worker": "b"},
        )
        self.catalog.append(
            session_id="run-1",
            actor="orchestrator",
            kind="session_finished",
            data={"status": "accepted", "units_total": 3, "units_accepted": 3, "attempts": 4, "tokens": 99},
        )
        session = self.catalog.session("run-1")
        self.assertEqual(session["status"], "accepted")
        self.assertEqual(session["units_accepted"], 3)
        self.assertEqual(session["tokens"], 99)

    def test_rebuild_restores_projections_from_the_chain(self):
        self.catalog.append(session_id="run-1", actor="orchestrator", kind="session_started", data={"task": "t"})
        self.catalog._conn.execute("DELETE FROM sessions")  # projections are disposable
        self.assertIsNone(self.catalog.session("run-1"))
        self.catalog.rebuild()
        self.assertIsNotNone(self.catalog.session("run-1"))

    def test_agent_versioning_follows_the_prompt_digest(self):
        self.assertEqual(self.catalog.next_agent_version("lead", "sha-a"), 1)
        self.catalog.append(
            session_id="run-1",
            actor="orchestrator",
            kind="agent_registered",
            data={
                "role": "lead",
                "version": 1,
                "prompt_path": "p.md",
                "prompt_sha": "sha-a",
                "model": "m",
                "tools": [],
            },
        )
        self.assertEqual(self.catalog.next_agent_version("lead", "sha-a"), 1)  # unchanged prompt
        self.assertEqual(self.catalog.next_agent_version("lead", "sha-b"), 2)  # changed prompt
        self.assertEqual(len(self.catalog.agents()), 1)

    def test_only_a_validated_skill_is_reusable(self):
        self.catalog.append(
            session_id="run-1",
            actor="skill-writer",
            kind="skill_registered",
            data={
                "name": "s",
                "version": 1,
                "task_kind": "audit",
                "path": "skills/s",
                "digest": "d",
                "gate": "rejected",
            },
        )
        self.assertIsNone(self.catalog.usable_skill("audit"))
        self.catalog.append(
            session_id="run-1",
            actor="skill-writer",
            kind="skill_registered",
            data={
                "name": "s",
                "version": 2,
                "task_kind": "audit",
                "path": "skills/s",
                "digest": "d2",
                "gate": "passed",
            },
        )
        usable = self.catalog.usable_skill("audit")
        self.assertIsNotNone(usable)
        self.assertEqual(usable["version"], 2)

    def test_open_catalog_creates_the_file(self):
        catalog = open_catalog(Path(self._tmp.name))
        try:
            self.assertTrue((Path(self._tmp.name) / "catalog.sqlite").is_file())
            self.assertEqual(catalog.counts()["exchanges"], 0)
        finally:
            catalog.close()


if __name__ == "__main__":
    unittest.main()
