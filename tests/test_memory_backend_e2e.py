"""Which store a real run writes to.

The unit tests can build the lead's store directly and still miss the bug this file
exists for: the lead used to build the JSON store itself, so a run with a database
configured wrote memory to a file and no test noticed. These tests run `orchestra
demo` end to end - the same path the container takes - and then look at where the
memory actually landed.
"""

import os
import tempfile
import unittest
from pathlib import Path

from orchestra.cli import main
from orchestra.neo4j_store import client_from_env

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIGURED = client_from_env(dict(os.environ)) is not None


class _RunHarness(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir()
        self.run_id = "run-memory-backend-0001"
        self._env = dict(os.environ)
        os.environ.update(
            {
                "ORCH_WORKSPACE": str(self.workspace),
                "ORCH_INPUTS": str(REPO_ROOT / "data"),
                "ORCH_PROVIDER": "mock",
                "ORCH_RUN_ID": self.run_id,
                "ORCH_MAX_WORKERS": "2",
                "ORCH_MAX_ATTEMPTS": "2",
                # The demo injects one fault so the revision path runs: without it the
                # run is not the run the container takes.
                "ORCH_DEMO_INJECT_FAULT": "1",
                "ORCH_LOG_LEVEL": "error",
            }
        )

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        self._tmp.cleanup()

    @property
    def memory_file(self) -> Path:
        return self.workspace / "memory" / "memory.jsonl"


class FileBackendTest(_RunHarness):
    def setUp(self):
        super().setUp()
        for key in ("ORCH_NEO4J_URL", "ORCH_NEO4J_PASSWORD"):
            os.environ.pop(key, None)

    def test_without_a_database_the_run_writes_the_json_file(self):
        self.assertEqual(main(["demo"]), 0)
        self.assertTrue(self.memory_file.is_file(), "the file store should have been used")
        self.assertIn(f"run:{self.run_id}", self.memory_file.read_text(encoding="utf-8"))


@unittest.skipUnless(CONFIGURED, "no Neo4j configured (ORCH_NEO4J_URL / ORCH_NEO4J_PASSWORD)")
class GraphBackendTest(_RunHarness):
    def setUp(self):
        super().setUp()
        client = client_from_env(dict(os.environ))
        assert client is not None
        client.run("MATCH (m:Memory) DETACH DELETE m")
        self.client = client

    def test_with_a_database_the_run_writes_the_graph_and_no_file(self):
        self.assertEqual(main(["demo"]), 0)
        rows = self.client.run("MATCH (m:Memory) RETURN m.source AS source, m.text AS text")
        sources = {str(row.get("source", "")) for row in rows}
        self.assertIn(
            f"run:{self.run_id}",
            sources,
            "the run's memory entry did not reach the graph: the lead is writing to a file",
        )
        self.assertFalse(
            self.memory_file.is_file(),
            "a run with a database configured must not also write memory.jsonl",
        )


if __name__ == "__main__":
    unittest.main()
