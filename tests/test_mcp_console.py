"""The MCP page and the registry rows a call leaves behind."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from orchestra.registry import Registry
from orchestra.web import Console


class McpConsoleTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.mcp_dir = root / "mcp"
        self.mcp_dir.mkdir()
        self.registry = Registry(self.workspace / "runs" / "r1" / "registry.sqlite", "r1")

    def tearDown(self) -> None:
        self.registry.close()
        self._tmp.cleanup()

    def test_a_call_leaves_one_row_and_is_listed(self) -> None:
        self.registry.record_mcp_call(
            server="filesystem-readonly", unit_id="u1", exit_code=0, duration_ms=42, manifest_sha256="abc123"
        )
        rows = self.registry.mcp_calls()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["server"], "filesystem-readonly")
        self.assertEqual(rows[0]["manifest_sha256"], "abc123")

    def test_the_page_lists_servers_and_calls(self) -> None:
        (self.mcp_dir / "filesystem-readonly.json").write_text(
            json.dumps(
                {
                    "name": "filesystem-readonly",
                    "version": "0.1.0",
                    "transport": "stdio",
                    "command": "npx",
                    "args": [],
                    "manifest_sha256": "abc123def456",
                    "approved_by": "user",
                }
            ),
            encoding="utf-8",
        )
        self.registry.record_mcp_call(
            server="filesystem-readonly", unit_id="u1", exit_code=0, duration_ms=42, manifest_sha256="abc123"
        )
        console = Console(self.workspace, mcp_dir=self.mcp_dir)
        status, html = console.render("/mcp")
        self.assertEqual(status, 200)
        self.assertIn("filesystem-readonly", html)
        self.assertIn("abc123def456", html)

    def test_an_empty_page_says_so(self) -> None:
        console = Console(self.workspace, mcp_dir=self.mcp_dir)
        status, html = console.render("/mcp")
        self.assertEqual(status, 200)
        self.assertIn("none installed", html)
        self.assertIn("no calls yet", html)


if __name__ == "__main__":
    unittest.main()
