"""The lead recalls before it plans, and records what the run established."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra.agents.lead import Lead
from orchestra.config import Config
from orchestra.contracts import TaskContract
from orchestra.registry import Registry


class LeadMemoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        (self.workspace / "runs" / "r1").mkdir(parents=True)
        self.registry = Registry(self.workspace / "runs" / "r1" / "registry.sqlite", "r1")
        self.lead = Lead.__new__(Lead)
        self.lead.task = "audit the sample repository"
        self.lead.registry = self.registry
        self.lead.log = mock.Mock()
        config = Config.__new__(Config)
        for name, value in (
            ("workspace", self.workspace),
            ("memory", True),
            ("memory_dir", ""),
            ("vault_file", ""),
            ("run_id", "r1"),
        ):
            object.__setattr__(config, name, value)
        self.lead.config = config

    def tearDown(self) -> None:
        self.registry.close()
        self._tmp.cleanup()

    def _events(self, kind: str) -> list[dict]:
        rows = self.registry._conn.execute(  # noqa: SLF001 - reading the log is the assertion
            "SELECT payload FROM events WHERE kind=? ORDER BY seq", (kind,)
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def _contract(self) -> TaskContract:
        return TaskContract.from_dict(
            {
                "id": "unit-a",
                "objective": "Read the module list and write the finding to the deliverable.",
                "deliverable": "runs/r1/unit-a.json",
                "acceptance": ["the finding names every module it read"],
                "allowed_tools": ["workspace.read"],
                "out_of_scope": ["editing source files"],
            }
        )

    def test_the_retrieval_is_recorded(self) -> None:
        self.lead._memory_record("accepted", [self._contract()])  # noqa: SLF001
        self.lead._memory_retrieve()  # noqa: SLF001
        record = self._events("memory_retrieved")[0]
        self.assertEqual(record["count"], 1)
        self.assertTrue(record["ids"][0].startswith("mem-"))

    def test_the_run_leaves_a_sourced_entry(self) -> None:
        self.lead._memory_record("accepted", [self._contract()])  # noqa: SLF001
        written = self._events("memory_written")[0]
        self.assertEqual(written["source"], "run:r1")
        self.assertEqual(written["scope"], "task")
        store = self.workspace / "memory" / "memory.jsonl"
        self.assertIn("finished accepted", store.read_text(encoding="utf-8"))

    def test_with_memory_off_nothing_is_written(self) -> None:
        object.__setattr__(self.lead.config, "memory", False)
        self.lead._memory_record("accepted", [self._contract()])  # noqa: SLF001
        self.assertEqual(self._events("memory_written"), [])
        self.assertFalse((self.workspace / "memory").exists())


if __name__ == "__main__":
    unittest.main()
