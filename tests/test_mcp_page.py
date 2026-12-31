"""The MCP page: what is installed, and what could be.

The page used to be the installed list alone. Nothing is installed in a fresh deployment, so
the page said "none installed" while the index shipped five servers, and a person reading it
reported MCP as broken (#252). "Available" is the half that was missing.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from orchestra import mcp as mcpmod
from orchestra.web import Console

PLAYWRIGHT = {
    "name": "playwright",
    "version": "0.1.0",
    "description": "Drive a headless Chromium.",
    "transport": "stdio",
    "command": "sh",
    "args": ["-c", "exec node cli.js"],
    "secrets": [],
    "image": "orchestra-mcp-playwright:local",
    "network": "web",
}
ECHO = {
    "name": "echo-local",
    "version": "0.1.0",
    "description": "Echo text.",
    "transport": "stdio",
    "command": "python",
    "args": ["/app/docker/mcp/echo_server.py"],
    "secrets": [],
}


class McpPageTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.mcp_dir = self.workspace / "mcp"
        self.index = root / "index.json"
        self.index.write_text(json.dumps([ECHO, PLAYWRIGHT]), encoding="utf-8")

    def console(self) -> Console:
        return Console(self.workspace, mcp_dir=self.mcp_dir, mcp_index=self.index)

    def test_a_fresh_deployment_shows_what_could_be_installed(self) -> None:
        # The bug Kevin reported: nothing installed, and the page said nothing at all about
        # the servers that are one decision away.
        status, html = self.console().render("/mcp")
        self.assertEqual(status, 200)
        self.assertIn("playwright", html)
        self.assertIn("echo-local", html)
        self.assertIn("not installed", html)
        self.assertIn("2 server(s) in the index, 0 installed", html)

    def test_an_installed_server_is_marked_and_listed_with_its_hash(self) -> None:
        mcpmod.install(
            mcpmod.Manifest(**{**ECHO, "args": list(ECHO["args"])}),
            install_dir=self.mcp_dir,
            approved=True,
            approver="user",
        )
        _, html = self.console().render("/mcp")
        self.assertIn("installed", html)
        self.assertIn("2 server(s) in the index, 1 installed", html)
        self.assertIn("approved by", html)

    def test_what_a_server_needs_is_on_the_page(self) -> None:
        # playwright is the one server with an image and the web network: a person deciding
        # whether to install it needs to see that, not discover it from an exit code.
        _, html = self.console().render("/mcp")
        self.assertIn("orchestra-mcp-playwright:local", html)
        self.assertIn("web", html)

    def test_a_console_without_an_index_says_why_rather_than_looking_empty(self) -> None:
        console = Console(self.workspace, mcp_dir=self.mcp_dir)
        _, html = console.render("/mcp")
        self.assertIn("ORCH_MCP_INDEX", html)

    def test_the_shipped_index_is_what_the_page_shows(self) -> None:
        # The deployment points ORCH_MCP_INDEX at this file, so a server that disappears from
        # it is a server nobody can find. The check is on the file the image ships.
        shipped = Path("data/mcp/index.json")
        self.assertTrue(shipped.is_file())
        names = {manifest.name for manifest in mcpmod.search(shipped, "")}
        self.assertIn("playwright", names)
        console = Console(self.workspace, mcp_dir=self.mcp_dir, mcp_index=shipped)
        _, html = console.render("/mcp")
        for name in sorted(names):
            with self.subTest(server=name):
                self.assertIn(name, html)


if __name__ == "__main__":
    unittest.main()
