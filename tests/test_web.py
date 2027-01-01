import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from orchestra.catalog import Catalog, catalog_path
from orchestra.web import Console, serve


def build_workspace(root: Path) -> Path:
    """A catalog with one finished session plus the run files the console reads."""
    workspace = root / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    catalog = Catalog(catalog_path(workspace))
    try:
        catalog.append(
            session_id="run-web-01",
            actor="orchestrator",
            kind="session_started",
            data={"task": "audit the sample repo", "provider": "mock", "model_lead": "l", "model_worker": "w"},
        )
        catalog.append(
            session_id="run-web-01",
            actor="orchestrator",
            kind="agent_registered",
            data={
                "role": "lead",
                "version": 1,
                "prompt_path": "src/orchestra/prompts/lead.md",
                "prompt_sha": "a" * 64,
                "model": "l",
                "tools": ["plan"],
            },
        )
        catalog.append(
            session_id="run-web-01",
            actor="lead",
            kind="plan",
            model="mock-lead",
            prompt="system prompt",
            response='{"units": []}',
            tokens_in=10,
            tokens_out=5,
        )
        catalog.append(
            session_id="run-web-01",
            actor="skill-writer",
            kind="skill_registered",
            data={
                "name": "repository-static-audit",
                "version": 1,
                "task_kind": "audit",
                "description": "Use when auditing",
                "path": "skills/repository-static-audit",
                "digest": "b" * 64,
                "gate": "passed",
            },
        )
        catalog.append(
            session_id="run-web-01",
            actor="orchestrator",
            kind="session_finished",
            data={"status": "accepted", "units_total": 2, "units_accepted": 2, "attempts": 2, "tokens": 15},
        )
    finally:
        catalog.close()

    run_dir = workspace / "runs" / "run-web-01"
    run_dir.mkdir(parents=True)
    (run_dir / "registry.json").write_text(
        json.dumps(
            {
                "tasks": [
                    {
                        "id": "audit-mod_01_config",
                        "status": "accepted",
                        "attempts": 1,
                        "verdict": "ACCEPT",
                        "deliverable": "runs/run-web-01/artifacts/findings/mod_01_config.json",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "report.md").write_text("# Run run-web-01\n\n- **Status**: `accepted`\n", encoding="utf-8")
    return workspace


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = build_workspace(Path(self._tmp.name))
        self.console = Console(self.workspace)

    def tearDown(self):
        self._tmp.cleanup()

    def test_the_old_sessions_route_redirects_to_the_runs_table(self):
        # `/` is the flight deck and the session table is `/runs` (#232): `/sessions` moved, and
        # a bookmark from before the move still lands somewhere useful.
        status, body = self.console.render("/sessions")
        self.assertEqual(status, 308)
        self.assertEqual(body, "")
        status, body = self.console.render("/runs")
        self.assertEqual(status, 200)
        self.assertIn("run-web-01", body)
        self.assertIn("accepted", body)

    def test_the_flight_deck_is_at_deck_and_carries_the_kpis(self):
        # It used to be the home; the chat is the front door now (#354).
        status, body = self.console.render("/deck")
        self.assertEqual(status, 200)
        self.assertIn("Internal view of this deployment", body)
        self.assertIn("active now", body)
        self.assertIn("errors 24h / 7d / 30d", body)
        self.assertIn("run-web-01", body)  # the last runs are on the same screen

    def test_the_flight_deck_renders_zeroes_when_the_numbers_cannot_be_read(self):
        # The page is a view: a read that fails shows zeroes, not a traceback (#273). It used to
        # fall back to an Overview with no windows and then raise `KeyError: '24h'` asking it for
        # one, which is what a Windows host saw on every page load.
        with mock.patch("orchestra.console_stats.overview", side_effect=AttributeError("no geteuid")):
            status, body = self.console.render("/deck")
        self.assertEqual(status, 200)
        self.assertIn("Internal view of this deployment", body)
        self.assertIn("errors 24h / 7d / 30d", body)

    def test_the_overview_is_served_as_json(self):
        import json

        status, body = self.console.render("/api/overview")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["sessions_total"], 1)
        self.assertIn("windows", payload)

    def test_session_page_shows_units_and_exchanges(self):
        status, body = self.console.render("/session/run-web-01")
        self.assertEqual(status, 200)
        self.assertIn("audit-mod_01_config", body)
        self.assertIn("mock-lead", body)
        self.assertIn("sha ", body)
        self.assertIn("report.md", body)

    def test_a_live_page_keeps_what_the_person_opened(self):
        # The session page reloads itself every 2 s while the run is going. A plain
        # reload closes every <details>, so reading a running session was impossible:
        # the section shut under the reader. Each one carries a stable key, and the
        # script puts the open state back after the reload.
        body = self.console.render("/session/run-web-01")[1]
        self.assertIn('data-key="exchange-', body)
        self.assertIn('data-key="report"', body)
        self.assertIn("orchestra-open:", body)
        self.assertIn('localStorage.setItem', body)
        self.assertIn('document.querySelectorAll("details[data-key]")', body)
        # A key that came from a position would move when a new exchange arrives.
        self.assertNotIn('data-key="0"', body)

    def test_agents_and_skills_pages(self):
        self.assertIn("lead", self.console.render("/agents")[1])
        self.assertIn("repository-static-audit", self.console.render("/skills")[1])

    def test_chain_page_reports_the_head(self):
        status, body = self.console.render("/chain")
        self.assertEqual(status, 200)
        self.assertIn("intact", body)
        self.assertIn("head hash", body)

    def test_unknown_session_is_a_404(self):
        self.assertEqual(self.console.render("/session/nope")[0], 404)
        self.assertEqual(self.console.render("/nothing-here")[0], 404)

    def test_html_is_escaped(self):
        catalog = Catalog(catalog_path(self.workspace))
        try:
            catalog.append(
                session_id="run-web-02",
                actor="lead",
                kind="note",
                prompt="<script>alert(1)</script>",
                response="<b>x</b>",
            )
        finally:
            catalog.close()
        body = self.console.render("/session/run-web-02")[1]
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertIn("&lt;script&gt;", body)

    def test_api_returns_json(self):
        payload = json.loads(self.console.render("/api/sessions")[1])
        self.assertEqual(payload[0]["id"], "run-web-01")

    def test_export_writes_static_pages(self):
        out = Path(self._tmp.name) / "console"
        written = self.console.export(out)
        names = sorted(path.name for path in written)
        self.assertIn("index.html", names)
        self.assertIn("deck.html", names)
        self.assertIn("session-run-web-01.html", names)
        # The chat is the front door, so index.html is the chat (#354); the flight deck, which
        # carries the last runs, has its own file.
        index = (out / "index.html").read_text(encoding="utf-8")
        self.assertIn("<h1>Chat</h1>", index)
        deck = (out / "deck.html").read_text(encoding="utf-8")
        self.assertIn('href="session-run-web-01.html"', deck)


class ServerTests(unittest.TestCase):
    def test_http_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = build_workspace(Path(tmp))
            server = serve(workspace, "127.0.0.1", 0)
            port = server.server_port
            thread_server = server
            import threading

            thread = threading.Thread(target=thread_server.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/deck", timeout=5) as response:
                    body = response.read().decode("utf-8")
                self.assertEqual(response.status, 200)
                self.assertIn("run-web-01", body)
            finally:
                thread_server.shutdown()
                thread_server.server_close()

    def test_a_missing_catalog_is_explained_not_fatal(self):
        # The console used to refuse to start without a catalogue, which was the other half of
        # #245: refusing to start and creating one as root were both ways of not showing what
        # is actually there. It now starts and says what is missing.
        with tempfile.TemporaryDirectory() as tmp:
            server = serve(Path(tmp), "127.0.0.1", 0)
            thread_server = threading.Thread(target=server.serve_forever, daemon=True)
            thread_server.start()
            try:
                port = server.server_port
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/chain", timeout=5) as response:
                    body = response.read().decode("utf-8")
                self.assertEqual(response.status, 200)
                self.assertIn("no catalogue", body.lower())
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()


class PromptIsShownWholeTest(unittest.TestCase):
    """#191: the console is a view of the catalogue, not a shortened copy of it."""

    def test_a_long_prompt_is_rendered_whole_and_its_size_is_given(self) -> None:
        from orchestra.web import full_block

        text = "x" * 20_000 + "THE-END-OF-THE-PROMPT"
        rendered = full_block(text, "prompt")
        # Every character the catalogue holds reaches the page.
        self.assertIn("THE-END-OF-THE-PROMPT", rendered)
        self.assertIn(f"{len(text):,} characters", rendered)
        self.assertIn(f"about {len(text) // 4:,} tokens", rendered)
        # And the block scrolls rather than growing without limit.
        self.assertIn("max-height", rendered)

    def test_an_empty_prompt_says_so_instead_of_vanishing(self) -> None:
        from orchestra.web import full_block

        rendered = full_block("", "prompt")
        self.assertIn("0 characters", rendered)

    def test_the_console_has_no_silent_cut_left(self) -> None:
        import inspect

        from orchestra import web

        source = inspect.getsource(web)
        # A four-digit slice of a prompt, a response or a report was the bug: it showed the
        # beginning and said nothing about the rest.
        for pattern in ("prompt[:", "response[:", "report[:"):
            with self.subTest(pattern=pattern):
                self.assertNotIn(pattern, source)


class CatalogueOwnershipTest(unittest.TestCase):
    """The console reads the catalogue and never creates it (#245).

    A console page opened the catalogue read-write. The console runs as root, the lead as uid
    10001, so the page created `catalog.sqlite` (and its WAL index) owned by root - and the
    lead then failed with `sqlite3.OperationalError: unable to open database file` on its next
    start. These tests hold the property that made that possible: rendering changes nothing.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        (self.workspace / "state").mkdir(parents=True)
        self.console = Console(self.workspace)

    def tearDown(self):
        self._tmp.cleanup()

    def _every_route(self) -> list[str]:
        from orchestra.web import NAV_GROUPS

        routes = [href for _name, links in NAV_GROUPS for href, _label, _key in links]
        return routes + ["/runs", "/runs/whatever", "/api/overview", "/api/runs", "/api/analytics",
                         "/api/catalog", "/api/sessions"]

    def test_rendering_every_page_creates_no_catalogue(self) -> None:
        from orchestra.catalog import catalog_path

        for route in self._every_route():
            status, _page = self.console.render(route)
            self.assertIn(status, {200, 404}, route)
        self.assertFalse(catalog_path(self.workspace).exists(),
                         "a page created the catalogue; that is the bug this test exists for")
        self.assertEqual(list((self.workspace / "state").iterdir()), [])
        # A page that needs the catalogue file says it is missing; the monitoring pages show
        # zeroes, which is the truth about an empty workspace.
        for route in ("/chain", "/agents", "/skills"):
            self.assertIn("no catalogue", self.console.render(route)[1].lower(), route)
        self.assertIn("no agent registered", self.console.render("/catalog")[1])

    def test_a_catalogue_that_exists_is_read_and_left_alone(self) -> None:
        from orchestra.catalog import catalog_path, open_catalog

        catalog = open_catalog(self.workspace)
        catalog.append(session_id="run-1", actor="lead", kind="session_started", model="gpt-lead")
        catalog.append(session_id="run-1", actor="lead", kind="session_finished",
                       data={"status": "accepted", "units_total": 1, "units_accepted": 1,
                             "attempts": 1, "tokens": 12})
        catalog.close()
        path = catalog_path(self.workspace)
        path.chmod(0o444)  # a catalogue this process may read but not write
        before = path.stat()
        for route in ("/", "/runs", "/runs/run-1", "/chain", "/agents", "/skills", "/catalog"):
            status, _page = self.console.render(route)
            self.assertEqual(status, 200, route)
        after = path.stat()
        self.assertEqual((before.st_mode, before.st_mtime), (after.st_mode, after.st_mtime),
                         "the reader changed the file it was only supposed to read")

    def test_an_unopenable_catalogue_explains_the_uid(self) -> None:
        import sqlite3
        from unittest import mock

        from orchestra.catalog import CatalogUnavailable, open_catalog

        real_connect = sqlite3.connect

        def refuse(*args, **kwargs):
            if "catalog.sqlite" in str(args[0]):
                raise sqlite3.OperationalError("unable to open database file")
            return real_connect(*args, **kwargs)

        with mock.patch("sqlite3.connect", side_effect=refuse), \
                self.assertRaises(CatalogUnavailable) as caught:
            open_catalog(self.workspace)
        message = str(caught.exception)
        self.assertIn("unable to open database file", message)
        self.assertIn("uid", message)
        self.assertIn("a catalogue another uid owns", message)

    def test_the_console_starts_without_a_catalogue(self) -> None:
        from orchestra.web import serve

        server = serve(self.workspace, "127.0.0.1", 0)
        try:
            self.assertTrue(server.server_port)
        finally:
            server.server_close()


class InterfaceNameTest(unittest.TestCase):
    """The interface is called Orchestra, and the header says so (#244).

    It used to call itself "orchestra catalog", which read like the `orchestra catalog` command
    and like a description of the page rather than a name. The owner asked for the name alone:
    "Orchestra", not "Orchestra Catalog".
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = build_workspace(Path(self._tmp.name))
        self.console = Console(self.workspace)

    def tearDown(self):
        self._tmp.cleanup()

    def test_the_header_carries_the_name_and_nothing_else(self):
        _, page = self.console.render("/")
        # The name lives in the sidebar's brand, and the header's h1 is the page's own title.
        self.assertIn('<div class="brand"><span class="dot"></span>Orchestra</div>', page)
        self.assertIn("<h1>Chat</h1>", page)
        self.assertNotIn("<h1>orchestra catalog</h1>", page)
        self.assertNotIn("orchestra catalog", page)

    def test_the_page_title_is_the_page_and_the_product(self):
        _, page = self.console.render("/runs")
        self.assertIn("<title>Runs - Orchestra</title>", page)

    def test_the_command_line_announces_the_same_name(self):
        from orchestra.entrypoints import console as console_entry

        source = Path(console_entry.__file__).read_text(encoding="utf-8")
        self.assertIn('print(f"Orchestra on http://', source)


class ControlsTest(unittest.TestCase):
    """The controls a person types in look like the rest of the interface (#244).

    The owner's words: "fait en sorte que les inputs soit plus stylés, actuellement input tres
    basique". What that means in practice is a real label instead of a placeholder, a focus ring
    a keyboard user can see, and a select that does not draw the browser's own arrow.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = build_workspace(Path(self._tmp.name))
        self.console = Console(self.workspace)

    def tearDown(self):
        self._tmp.cleanup()

    def test_every_filter_has_a_label_not_only_a_placeholder(self):
        _, page = self.console.render("/runs")
        for label in ("search", "status", "model", "since", "until", "min tokens", "sort"):
            self.assertIn(f"<span>{label}</span>", page)
        self.assertEqual(page.count('class="field'), 8)  # seven fields and the checkbox

    def test_the_form_can_be_reset(self):
        _, page = self.console.render("/runs?q=audit&status=failed")
        self.assertIn('<a class="reset" href="/runs">reset</a>', page)

    def test_the_stylesheet_carries_the_control_rules(self):
        from orchestra.web import CSS

        self.assertIn("input[type=\"search\"]:focus", CSS)
        self.assertIn("box-shadow: 0 0 0 3px rgba(138, 180, 255, .16)", CSS)
        self.assertIn("data:image/svg+xml", CSS)  # the select's own arrow
        self.assertIn(".filters {", CSS)
