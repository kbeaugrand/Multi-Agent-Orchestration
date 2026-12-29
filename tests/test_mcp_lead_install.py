"""The lead searches the index and installs, or asks first, during a run."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra.agents.lead import Lead
from orchestra.config import Config
from orchestra.registry import Registry

INDEX = [
    {
        "name": "echo-local",
        "version": "0.1.0",
        "description": "A local stdio MCP server that echoes text, used to read files and echo them back.",
        "transport": "stdio",
        "command": "python",
        "args": ["/app/docker/mcp/echo_server.py", "--self-test"],
        "secrets": [],
    }
]
TASK = "Read the modules of the sample repository and echo a summary of what they contain."


class LeadMcpInstallTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.mcp_dir = root / "mcp"
        self.index = root / "index.json"
        self.index.write_text(json.dumps(INDEX), encoding="utf-8")
        self.registry = Registry(root / "registry.sqlite", "r1")
        self.lead = Lead.__new__(Lead)
        self.lead.task = TASK
        self.lead.registry = self.registry
        self.lead.log = mock.Mock()
        config = Config.__new__(Config)
        for name, value in (
            ("mcp_dir", str(self.mcp_dir)),
            ("mcp_index", str(self.index)),
        ):
            object.__setattr__(config, name, value)
        self.lead.config = config
        self._env = mock.patch.dict(os.environ, {}, clear=False)

    def tearDown(self) -> None:
        self._env.stop()
        self.registry.close()
        self._tmp.cleanup()

    def _events(self, kind: str) -> list[dict]:
        rows = self.registry._conn.execute(  # noqa: SLF001 - reading the log is the assertion
            "SELECT payload FROM events WHERE kind=? ORDER BY seq", (kind,)
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def test_the_search_is_recorded_even_when_nothing_matches(self) -> None:
        os.environ["ORCH_MCP_REQUIRE_APPROVAL"] = "1"
        self.lead.task = "zzzz qqqq"
        self.assertEqual(self.lead._acquire_mcp(), [])  # noqa: SLF001 - the method under test
        self.assertEqual(self._events("mcp_search")[0]["candidates"], [])

    def test_with_approval_required_the_install_is_only_proposed(self) -> None:
        os.environ["ORCH_MCP_REQUIRE_APPROVAL"] = "1"
        self.assertEqual(self.lead._acquire_mcp(), [])  # noqa: SLF001
        record = self._events("mcp_install")[0]
        self.assertFalse(record["applied"])
        self.assertTrue(record["approval_required"])
        self.assertEqual(record["agent"], "lead")
        self.assertFalse((self.mcp_dir / "echo-local.json").exists())

    def test_with_approval_off_the_install_applies_and_says_so(self) -> None:
        os.environ["ORCH_MCP_REQUIRE_APPROVAL"] = "0"
        self.assertEqual(self.lead._acquire_mcp(), ["mcp:echo-local"])  # noqa: SLF001
        record = self._events("mcp_install")[0]
        self.assertTrue(record["applied"])
        self.assertFalse(record["approval_required"])
        installed = json.loads((self.mcp_dir / "echo-local.json").read_text(encoding="utf-8"))
        self.assertEqual(installed["installed_by"], "lead")
        self.assertEqual(installed["approved_by"], "none (approval disabled)")

    def test_a_server_installed_in_the_run_is_grantable_in_the_same_run(self) -> None:
        os.environ["ORCH_MCP_REQUIRE_APPROVAL"] = "0"
        self.lead._acquire_mcp()  # noqa: SLF001
        from orchestra.mcp import tool_names

        self.assertEqual(tool_names(self.mcp_dir), ["mcp:echo-local"])

    def test_an_installed_server_is_not_installed_twice(self) -> None:
        os.environ["ORCH_MCP_REQUIRE_APPROVAL"] = "0"
        self.lead._acquire_mcp()  # noqa: SLF001
        self.assertEqual(self.lead._acquire_mcp(), [])  # noqa: SLF001
        self.assertEqual(len(self._events("mcp_install")), 1)


class TaskSearchTest(unittest.TestCase):
    def test_a_sentence_finds_a_server_a_substring_search_would_miss(self) -> None:
        from orchestra.mcp import search, search_for_task

        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp) / "index.json"
            index.write_text(json.dumps(INDEX), encoding="utf-8")
            self.assertEqual(search(index, TASK), [])
            self.assertEqual([m.name for m in search_for_task(index, TASK)], ["echo-local"])

    def test_a_missing_index_is_not_an_error(self) -> None:
        from orchestra.mcp import search_for_task

        self.assertEqual(search_for_task(Path("/nonexistent/index.json"), TASK), [])


if __name__ == "__main__":
    unittest.main()
