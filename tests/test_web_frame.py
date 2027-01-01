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
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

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
        self.assertIn('href="/" class="active">Conversations</a>', page)

    def test_the_sidebar_is_the_only_navigation(self) -> None:
        _, page = self.console.render("/")
        self.assertIn('<aside class="rail">', page)
        self.assertIn('<nav aria-label="every page">', page)
        # The header no longer carries the links: one navigation, not two.
        header = page.split("<header>", 1)[1].split("</header>", 1)[0]
        self.assertNotIn('class="navgroup"', header)

if __name__ == "__main__":
    unittest.main()


class ChatLookTest(unittest.TestCase):
    """The chat reads as a chat (#356): an invitation, previews, bubbles, a composer in reach."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir(parents=True)
        self.queue = Path(self._tmp.name) / "queue"
        self.queue.mkdir()
        open_catalog(self.workspace).close()
        self.console = Console(self.workspace, queue_dir=self.queue)
        self._conversation("run-one", [
            (1000.0, "person", {"type": "message", "text": "audit the sample repo"}),
            (1001.0, "orchestrator", {"type": "say", "text": "I started with the tests"}),
        ])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _conversation(self, run_id: str, records: list[tuple[float, str, dict]]) -> None:
        import json

        directory = self.workspace / "runs" / run_id
        directory.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"at": at, "from": speaker, "message": message})
                 for at, speaker, message in records]
        (directory / "console.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_the_front_door_is_an_invitation_not_a_form(self) -> None:
        _, page = self.console.render("/")
        self.assertIn('<div class="hero">', page)
        self.assertIn("<h2>What should the team do?</h2>", page)
        self.assertIn('class="composer big"', page)
        self.assertIn('<button type="submit">Send</button>', page)

    def test_the_list_shows_what_was_said_last(self) -> None:
        _, page = self.console.render("/")
        # The title is the first message, the preview is the last turn: the two are different
        # spans, and a row that showed the first message twice would be the defect (#373).
        self.assertIn('<span class="title">audit the sample repo</span>', page)
        self.assertIn('<span class="preview">I started with the tests</span>', page)

    def test_a_conversation_is_bubbles_with_sides(self) -> None:
        _, page = self.console.render("/chat/run-one")
        self.assertIn('<div class="msg me">', page)      # the person, on their own side
        self.assertIn('<div class="msg them">', page)    # the team
        self.assertIn('class="avatar"', page)
        self.assertIn('<div class="bubble">', page)
        self.assertIn("audit the sample repo", page)
        self.assertIn("I started with the tests", page)

    def test_a_closed_console_gets_a_form_that_starts_a_new_run(self) -> None:
        # The owner's report (#377): a finished conversation had no form and no explanation, so
        # the page read as broken. The box now starts a new run, and says why it is not the
        # same box.
        _, page = self.console.render("/chat/run-one")
        self.assertNotIn('action="/chat/run-one"', page, "a closed console cannot take a message")
        self.assertIn('action="/runs/new"', page)
        self.assertIn('name="task"', page)
        self.assertIn("cannot reach it", page)
        self.assertIn("starts a new conversation", page)

    def test_a_finished_conversation_offers_to_run_the_same_request_again(self) -> None:
        # Kevin: "Enfin le relancer" (#377). The same request, one click, without retyping it.
        _, page = self.console.render("/chat/run-one")
        self.assertIn('class="relaunch"', page)
        self.assertIn("Relaunch this run", page)
        self.assertIn('value="audit the sample repo"', page)
        self.assertIn('action="/runs/new"', page)

    def test_a_live_console_takes_the_message_and_gets_no_second_form(self) -> None:
        (self.workspace / "runs" / "run-one" / "console.sock").write_text("", encoding="utf-8")
        _, page = self.console.render("/chat/run-one")
        self.assertIn('class="composer sticky"', page)
        self.assertIn('action="/chat/run-one"', page)
        self.assertNotIn('action="/runs/new"', page, "a live console takes the message itself")
        self.assertNotIn('class="relaunch"', page, "a live run is not relaunched, it is answered")

    def test_a_console_without_a_queue_says_it_cannot_start_one(self) -> None:
        console = Console(self.workspace)
        _, page = console.render("/chat/run-one")
        self.assertNotIn('action="/runs/new"', page)
        self.assertIn("cannot start another one", page)


class ChatRenderingTest(unittest.TestCase):
    """The chat renders as a chat, and the flight deck is the internal view (#358).

    The owner's verdict on the previous slice was "ca ne ressemble toujours pas a un tchat": the
    structure was there but the message list collapsed. These hold the two things that were
    actually wrong - the message container reused the conversation-row class, so every bubble was
    a grid cell across the page, and the chat carried the catalog's footer - plus the framing he
    asked for: the deck is a technical view, not a front door.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir(parents=True)
        self.queue = Path(self._tmp.name) / "queue"
        self.queue.mkdir()
        open_catalog(self.workspace).close()
        self.console = Console(self.workspace, queue_dir=self.queue)
        directory = self.workspace / "runs" / "run-one"
        directory.mkdir(parents=True)
        import json

        (directory / "console.log").write_text("\n".join([
            json.dumps({"at": 1767270000.0, "from": "person",
                        "message": {"type": "message", "text": "audit the repo"}}),
            json.dumps({"at": 1767270060.0, "from": "orchestrator",
                        "message": {"type": "say", "text": "started with the tests"}}),
        ]) + "\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_the_thread_is_not_the_conversation_row_class(self) -> None:
        _, page = self.console.render("/chat/run-one")
        # `.thread` is the conversation row in the list (a grid). Reusing it for the message
        # container made every bubble a grid cell the width of the page.
        self.assertIn('<div class="messages">', page)
        self.assertNotIn('<div class="thread"><div class="msg', page)

    def test_a_conversation_carries_no_catalog_footer(self) -> None:
        _, page = self.console.render("/chat/run-one")
        self.assertNotIn("Read-only view of the append-only catalog", page)
        _, deck = self.console.render("/deck")
        self.assertIn("Read-only view of the append-only catalog", deck)

    def test_a_conversation_is_named_by_what_was_said_first(self) -> None:
        _, page = self.console.render("/chat/run-one")
        self.assertIn("<h1>audit the repo</h1>", page)
        self.assertNotIn("<h1>Chat run-one</h1>", page)

    def test_a_bubble_shows_a_clock_not_a_timestamp(self) -> None:
        _, page = self.console.render("/chat/run-one")
        self.assertIn(">12:20<", page)
        self.assertNotIn("2026-01-01T", page)

    def test_the_flight_deck_is_the_internal_diagnostics_view(self) -> None:
        _, page = self.console.render("/deck")
        self.assertIn("<h1>Diagnostics</h1>", page)
        self.assertIn("Internal view of this deployment", page)
        self.assertIn("diagnose", page)
        # Starting a run belongs to the front door: a diagnostics page that also asks for work
        # would be two front doors.
        self.assertNotIn('action="/runs/new"', page)
        self.assertIn('href="/deck" class="active">Diagnostics</a>', page)


class PageTitleOnceTest(unittest.TestCase):
    """A page says its title once, and a table shows a time (#360).

    Seen in the screenshots, not in a test: the shell names the page in the header, and several
    bodies printed the same name again as an h1 just below it.
    """

    def setUp(self) -> None:
        import sys

        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from tests.test_web import build_workspace

        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = build_workspace(Path(self._tmp.name))
        self.console = Console(self.workspace)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_no_page_prints_its_own_title_twice(self) -> None:
        for route in ("/runs", "/schedules", "/credentials", "/web", "/mcp", "/memory", "/deck"):
            with self.subTest(route=route):
                status, page = self.console.render(route)
                self.assertEqual(status, 200)
                # One heading per document: the shell's. A body that prints its own title again
                # is the duplication the screenshots showed.
                self.assertEqual(page.count("<h1>"), 1, route)

    def test_the_runs_page_prints_its_pager_once(self) -> None:
        _, page = self.console.render("/runs")
        self.assertEqual(page.count("of 1 run(s)."), 1)

    def test_the_started_column_reads_as_a_date_and_a_time(self) -> None:
        _, page = self.console.render("/runs")
        self.assertNotIn("T14:", page.split("<tbody>", 1)[1].split("</tbody>", 1)[0])
        self.assertIn("<td class=\"muted mono\">", page)


class ChatLiveTest(unittest.TestCase):
    """The conversation updates in place (#366): no reload, and the input stays live.

    The script itself runs in the browser, so what is held here is what the page hands it: the
    run it is about, whether the run is going, the markup it appends to, and the absence of the
    meta refresh that used to wipe the composer every ten seconds.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir(parents=True)
        self.queue = Path(self._tmp.name) / "queue"
        self.queue.mkdir()
        open_catalog(self.workspace).close()
        self.console = Console(self.workspace, queue_dir=self.queue)
        directory = self.workspace / "runs" / "run-live"
        directory.mkdir(parents=True)
        import json

        (directory / "console.log").write_text(json.dumps(
            {"at": 1767270000.0, "from": "person",
             "message": {"type": "message", "text": "audit the repo"}}) + "\n", encoding="utf-8")
        (directory / "console.sock").write_text("", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_running_conversation_tells_the_script_it_is_live(self) -> None:
        with mock.patch.object(Console, "_run_is_running", return_value=True):
            _, page = self.console.render("/chat/run-live")
        self.assertIn('data-run="run-live"', page)
        self.assertIn('data-live="1"', page)
        self.assertIn("setInterval(poll, 1500)", page)

    def test_a_finished_conversation_does_not_poll_forever(self) -> None:
        with mock.patch.object(Console, "_run_is_running", return_value=False):
            _, page = self.console.render("/chat/run-live")
        self.assertIn('data-live="0"', page)

    def test_the_page_no_longer_reloads_itself(self) -> None:
        with mock.patch.object(Console, "_run_is_running", return_value=True):
            _, page = self.console.render("/chat/run-live")
        # A meta refresh would wipe what the person is typing, which is the whole point of #366.
        self.assertNotIn('http-equiv="refresh"', page)

    def test_without_the_script_the_form_still_posts(self) -> None:
        _, page = self.console.render("/chat/run-live")
        self.assertIn('action="/chat/run-live"', page)
        self.assertIn('method="post"', page)
        self.assertIn('name="text"', page)

    def test_other_pages_do_not_carry_the_chat_script(self) -> None:
        _, page = self.console.render("/deck")
        self.assertNotIn("setInterval(poll, 1500)", page)


class ConversationListTest(unittest.TestCase):
    """The list reads as a list of conversations (#373)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir(parents=True)
        open_catalog(self.workspace).close()
        self.console = Console(self.workspace)
        import json

        directory = self.workspace / "runs" / "run-list"
        directory.mkdir(parents=True)
        (directory / "console.log").write_text(json.dumps(
            {"at": 1767270000.0, "from": "person",
             "message": {"type": "message", "text": "audit the repo please"}}) + "\n",
            encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_the_title_is_the_first_message_and_the_run_id_is_a_footnote(self) -> None:
        _, page = self.console.render("/")
        self.assertIn('<span class="title">audit the repo please</span>', page)
        self.assertIn('<span class="rid mono">run-list', page)

    def test_a_relative_time_reads_as_one(self) -> None:
        from orchestra.web import ago

        self.assertEqual(ago("2026-01-01T12:00:00+00:00", now=datetime(2026, 1, 1, 12, 0, 20,
                                                                     tzinfo=timezone.utc)),
                         "just now")
        self.assertEqual(ago("2026-01-01T12:00:00+00:00", now=datetime(2026, 1, 1, 12, 12,
                                                                     tzinfo=timezone.utc)),
                         "12 min ago")
        self.assertEqual(ago("2026-01-01T12:00:00+00:00", now=datetime(2026, 1, 1, 15, 0,
                                                                     tzinfo=timezone.utc)),
                         "3 h ago")
        # Under a day the hours are more useful than "yesterday"; past that, the day is.
        self.assertEqual(ago("2026-01-01T12:00:00+00:00", now=datetime(2026, 1, 2, 9, 0,
                                                                     tzinfo=timezone.utc)),
                         "21 h ago")
        self.assertEqual(ago("2026-01-01T12:00:00+00:00", now=datetime(2026, 1, 2, 14, 0,
                                                                     tzinfo=timezone.utc)),
                         "yesterday")
        self.assertEqual(ago("2025-12-20T12:00:00+00:00", now=datetime(2026, 1, 1, 12, 0,
                                                                     tzinfo=timezone.utc)),
                         "2025-12-20")

    def test_a_time_that_cannot_be_read_is_shown_as_it_is(self) -> None:
        from orchestra.web import ago

        self.assertEqual(ago("not a time"), "not a time")
