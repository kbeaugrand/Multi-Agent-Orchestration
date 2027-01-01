"""A catalogue that cannot be read says so (#364).

A probe rendered every route against a workspace whose `catalog.sqlite` holds garbage. Five pages
answered with a statement about the world - "0 sessions", "no run matches these filters", "no
exchange in 30 days", "no agent registered", "no session is running right now" - and two raised
`sqlite3.DatabaseError` out of `render`, which closes the connection on the person.

"No run matches these filters" and "the database is unreadable" are different sentences, and only
one of them is true. These tests hold the difference.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from orchestra.web import Console


class UnreadableCatalogueTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name) / "workspace"
        (self.workspace / "state").mkdir(parents=True)
        # A catalogue that exists and is not a database: the failure a person actually meets
        # after a disk problem or a half-restored volume.
        (self.workspace / "state" / "catalog.sqlite").write_bytes(b"this is not a database")
        self.queue = Path(self._tmp.name) / "queue"
        self.queue.mkdir()
        self.console = Console(self.workspace, queue_dir=self.queue)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_every_page_that_reads_the_catalogue_says_it_cannot(self) -> None:
        for route in ("/deck", "/runs", "/analytics", "/catalog", "/chain", "/live"):
            with self.subTest(route=route):
                status, page = self.console.render(route)
                self.assertEqual(status, 200)
                self.assertIn("cannot be read", page, route)
                self.assertIn("catalog.sqlite", page, route)

    def test_a_page_does_not_claim_nothing_exists_when_it_could_not_look(self) -> None:
        _, live = self.console.render("/live")
        self.assertNotIn("No session is running right now", live)
        self.assertIn("cannot be read", live)
        # The pages that still render their tables say the tables cannot be trusted.
        for route in ("/deck", "/runs", "/analytics", "/catalog"):
            with self.subTest(route=route):
                _, page = self.console.render(route)
                self.assertIn("Nothing below is a statement about your runs", page, route)

    def test_a_workspace_with_no_catalogue_is_still_a_different_state(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder) / "workspace"
            workspace.mkdir(parents=True)
            console = Console(workspace)
            status, page = console.render("/runs")
        self.assertEqual(status, 200)
        # Not the alarm: before the first run there is nothing to read, and that is not a fault.
        self.assertNotIn("cannot be read", page)


if __name__ == "__main__":
    unittest.main()
