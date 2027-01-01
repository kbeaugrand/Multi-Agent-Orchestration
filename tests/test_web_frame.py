"""The frame: a sidebar with every page, and the chat as the front door (#354).

The owner asked for the chat to be the default page and for a menu that lists every page, the
way the dashboards this console is measured against do it. What is held here is that the default
route is the chat, that the flight deck kept a route of its own, and that no page can quietly
lose a link: the sidebar is generated from the same list the routes use.
"""

from __future__ import annotations

import html
import tempfile
import unittest
from pathlib import Path

from orchestra.catalog import open_catalog
from orchestra.web import NAV_GROUPS, REDIRECTS, Console


class FrameTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir(parents=True)
        self.queue = Path(self._tmp.name) / "queue"
        self.queue.mkdir()
        open_catalog(self.workspace).close()
        self.console = Console(self.workspace, queue_dir=self.queue)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_the_front_door_is_the_chat(self) -> None:
        status, page = self.console.render("/")
        self.assertEqual(status, 200)
        self.assertIn("<h1>Chat</h1>", page)
        # The front door can start the thing it is about: the first message starts a run.
        self.assertIn('action="/runs/new"', page)
        self.assertIn('name="csrf"', page)
        self.assertNotIn("active now", page, "the flight deck's KPI strip is not the front door")

    def test_the_flight_deck_kept_a_route_of_its_own(self) -> None:
        status, page = self.console.render("/deck")
        self.assertEqual(status, 200)
        self.assertIn("active now", page)
        self.assertIn("errors 24h / 7d / 30d", page)

    def test_the_old_home_redirects_to_the_chat(self) -> None:
        self.assertEqual(REDIRECTS.get("/home"), "/")

    def test_the_sidebar_lists_every_page(self) -> None:
        _, page = self.console.render("/")
        for group, links in NAV_GROUPS:
            with self.subTest(group=group):
                self.assertIn(f'<span class="group">{group}</span>', page)
            for href, label, _key in links:
                with self.subTest(page=label):
                    self.assertIn(f'href="{href}"', page)
                    self.assertIn(f">{html.escape(label)}</a>", page)

    def test_the_current_page_is_marked_and_only_it(self) -> None:
        _, page = self.console.render("/")
        self.assertEqual(page.count('class="active"'), 1)
        self.assertIn('href="/" class="active">Chat</a>', page)

    def test_the_sidebar_is_the_only_navigation(self) -> None:
        _, page = self.console.render("/")
        self.assertIn('<aside class="rail">', page)
        self.assertIn('<nav aria-label="every page">', page)
        # The header no longer carries the links: one navigation, not two.
        header = page.split("<header>", 1)[1].split("</header>", 1)[0]
        self.assertNotIn('class="navgroup"', header)

if __name__ == "__main__":
    unittest.main()
