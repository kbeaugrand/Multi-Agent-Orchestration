"""The index this repository ships: what a person is offered, and what it can reach.

Three servers nobody asked for used to be offered by default (`echo-local`, `github-issues`,
`sqlite-readonly`), and the filesystem server was read-only, so a task that had to produce files
had nothing. What the index offers is a product decision, so it is asserted rather than described
(#256).
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from orchestra import mcp as mcpmod

INDEX = Path("data/mcp/index.json")


def entries() -> list[dict]:
    return json.loads(INDEX.read_text(encoding="utf-8"))


class ShippedIndexTest(unittest.TestCase):
    def setUp(self) -> None:
        self.entries = entries()
        self.by_name = {entry["name"]: entry for entry in self.entries}

    def test_it_offers_exactly_what_the_deployment_means_to_offer(self) -> None:
        self.assertEqual(
            sorted(self.by_name),
            ["filesystem-readonly", "filesystem-workspace", "playwright"],
        )

    def test_no_entry_is_offered_without_a_reason(self) -> None:
        # The three that were removed: a demo echo server, and two that only worked with a
        # credential or a database nobody had configured.
        for gone in ("echo-local", "github-issues", "sqlite-readonly"):
            with self.subTest(server=gone):
                self.assertNotIn(gone, self.by_name)

    def test_every_entry_is_a_manifest_the_runtime_accepts(self) -> None:
        # A malformed entry must fail here, not in a run that decided to install it.
        for entry in self.entries:
            with self.subTest(server=entry["name"]):
                manifest = mcpmod.search(INDEX, entry["name"])[0]
                self.assertEqual(manifest.name, entry["name"])
                manifest.validate()
                self.assertEqual(manifest.transport, "stdio")

    def test_the_read_only_server_targets_the_corpus(self) -> None:
        entry = self.by_name["filesystem-readonly"]
        self.assertEqual(entry["args"][-1], "/data")
        self.assertEqual(entry.get("network", "none"), "none")
        self.assertEqual(entry["secrets"], [])

    def test_the_filesystem_servers_run_from_the_base_image(self) -> None:
        # #260 replaced the dedicated image with node plus an internal registry in the base
        # worker image, so an entry names no image of its own and runs the installed binary.
        for name in ("filesystem-readonly", "filesystem-workspace"):
            with self.subTest(server=name):
                entry = self.by_name[name]
                self.assertEqual(entry["command"], "mcp-server-filesystem")
                self.assertNotIn("image", entry)

    def test_the_read_write_server_is_confined_to_the_unit_directory(self) -> None:
        # `/unit` is the one writable path an MCP container gets (role `unit`): not the
        # workspace, not another run, not the corpus, not the queue.
        entry = self.by_name["filesystem-workspace"]
        self.assertEqual(entry["args"][-1], "/unit")
        self.assertEqual(entry.get("network", "none"), "none")
        self.assertEqual(entry["secrets"], [])
        self.assertNotIn("image", entry)  # the base image runs it (#260)

    def test_the_browser_server_keeps_its_own_image_and_the_proxy(self) -> None:
        entry = self.by_name["playwright"]
        self.assertEqual(entry["network"], "web")
        self.assertEqual(entry["image"], "orchestra-mcp-playwright:local")

    def test_the_echo_server_stays_as_the_test_double(self) -> None:
        # Not offered, but not deleted: the session and isolation tests hold a real stdio
        # conversation with it, and that is worth more than one fewer file.
        self.assertTrue(Path("docker/mcp/echo_server.py").is_file())


if __name__ == "__main__":
    unittest.main()
