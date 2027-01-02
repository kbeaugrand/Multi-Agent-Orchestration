"""Chatting on the flight deck starts a run (#346).

The owner's decision on #232: the flight deck's chat field is the entry point, so the first
message is the run's task and the page hands the person that run's conversation. What is held
here is the honesty of the three states in between: the supervisor has not looked yet, it
refused the task, or a run exists - and no page claims a run started when no run id is recorded.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from orchestra.catalog import open_catalog
from orchestra.config import Config
from orchestra.entrypoints import console_runs
from orchestra.web import Console, serve


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is the answer, not a step to follow: the test wants to see the 303."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D102
        return None


class ChatStartsRunTest(unittest.TestCase):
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

    def _say(self, text: str) -> str:
        accepted, task_id = self.console.submit_task(
            task=text, token=self.console.csrf_token,
            origin="http://127.0.0.1:8080", host="127.0.0.1:8080",
        )
        self.assertTrue(accepted, task_id)
        return task_id

    def _record(self, task_id: str, payload: dict[str, object]) -> None:
        done = self.queue / "tasks" / "done"
        done.mkdir(parents=True, exist_ok=True)
        (done / f"{task_id}.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_the_first_message_is_the_task_and_the_page_waits_for_the_supervisor(self) -> None:
        task_id = self._say("audit the sample repo")
        written = json.loads((self.queue / "tasks" / f"{task_id}.json").read_text())
        self.assertEqual(written["task"], "audit the sample repo")
        # Nothing recorded yet: the page must not pretend a run exists.
        self.assertEqual(self.console.redirect_for(f"/start/{task_id}"), "")
        page = self.console.page_start(task_id)
        self.assertIsNotNone(page)
        assert page is not None
        self.assertIn("audit the sample repo", page.body)
        self.assertIn("has not started it yet", page.body)
        self.assertNotIn("Your run is going", page.body)
        self.assertEqual(page.refresh_s, 2, "a waiting page follows itself")

    def test_the_waiting_page_is_a_conversation_not_the_diagnostics_view(self) -> None:
        # Kevin, after sending his first message: the page came up unstyled with the catalog
        # footer and Diagnostics highlighted (#387). A person who just wrote something is in a
        # conversation, so the frame is the chat's.
        task_id = self._say("audit the sample repo")
        page = self.console.page_start(task_id)
        assert page is not None
        self.assertEqual(page.active, "chat")
        _, rendered = self.console.render(f"/start/{task_id}")
        self.assertIn('<div class="chatpage">', rendered)
        self.assertNotIn("Read-only view of the append-only catalog", rendered)
        self.assertIn('href="/" class="active">Conversations</a>', rendered)

    def test_a_refused_task_is_shown_in_the_same_frame(self) -> None:
        task_id = self._say("audit the sample repo")
        self._record(task_id, {"task": "audit the sample repo", "error": "no image configured"})
        page = self.console.page_start(task_id)
        assert page is not None
        self.assertEqual(page.active, "chat")

    def test_the_page_hands_over_the_conversation_once_the_run_exists(self) -> None:
        task_id = self._say("audit the sample repo")
        self._record(task_id, {"task": "audit the sample repo", "run_id": "run-abc123"})
        self.assertEqual(self.console.redirect_for(f"/start/{task_id}"), "/chat/run-abc123")
        page = self.console.page_start(task_id)
        assert page is not None
        self.assertIn("run-abc123", page.body)

    def test_a_refused_task_says_why_and_stops_refreshing(self) -> None:
        task_id = self._say("audit the sample repo")
        self._record(task_id, {"task": "audit the sample repo", "error": "no image configured"})
        page = self.console.page_start(task_id)
        assert page is not None
        self.assertIn("no image configured", page.body)
        self.assertEqual(page.refresh_s, 0, "a refused task will not become a run by waiting")
        self.assertEqual(self.console.redirect_for(f"/start/{task_id}"), "")

    def _old_task(self, age_s: int, *, claimed: bool = False) -> str:
        """A task the person sent `age_s` seconds ago, as the console writes it."""
        folder = self.queue / "tasks"
        folder.mkdir(parents=True, exist_ok=True)
        moment = datetime.now(timezone.utc) - timedelta(seconds=age_s)
        payload = {"task": "audit the sample repo", "source": "orchestra",
                   "created_at": moment.isoformat(timespec="seconds")}
        path = folder / ("t-old.json" if not claimed else "t-old.running")
        path.write_text(json.dumps(payload), encoding="utf-8")
        return "t-old"

    def test_a_task_nothing_picked_up_stops_refreshing_and_says_so(self) -> None:
        task_id = self._old_task(600)
        page = self.console.page_start(task_id)
        assert page is not None
        self.assertEqual(page.refresh_s, 0, "a page that spins forever says 'wait' and means nothing")
        self.assertIn("has not started", page.body)
        self.assertIn("Nothing has picked this task up", page.body)
        self.assertIn("stopped refreshing", page.body)
        self.assertIn("10 minute(s)", page.body)
        self.assertIn(str(self.queue / "tasks"), page.body)
        self.assertNotIn("Your run is going", page.body)

    def test_a_task_the_supervisor_took_says_that_instead(self) -> None:
        task_id = self._old_task(600, claimed=True)
        page = self.console.page_start(task_id)
        assert page is not None
        self.assertEqual(page.refresh_s, 0)
        self.assertIn("has taken this task", page.body)
        self.assertNotIn("Nothing has picked this task up", page.body)

    def test_a_task_within_the_bound_keeps_following(self) -> None:
        task_id = self._old_task(5)
        page = self.console.page_start(task_id)
        assert page is not None
        self.assertEqual(page.refresh_s, 2)

    def test_a_task_whose_age_cannot_be_read_keeps_following(self) -> None:
        folder = self.queue / "tasks"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "t-blind.json").write_text(json.dumps({"task": "audit"}), encoding="utf-8")
        page = self.console.page_start("t-blind")
        assert page is not None
        self.assertEqual(page.refresh_s, 2, "no timestamp is not proof of a stall")

    def test_an_old_task_that_became_a_run_still_hands_over_the_conversation(self) -> None:
        task_id = self._old_task(600)
        self._record(task_id, {"task": "audit the sample repo", "run_id": "run-abc123"})
        self.assertEqual(self.console.redirect_for(f"/start/{task_id}"), "/chat/run-abc123")

    def test_another_route_is_never_redirected(self) -> None:
        self.assertEqual(self.console.redirect_for("/"), "")
        self.assertEqual(self.console.redirect_for("/chat/run-abc123"), "")

    def test_the_run_id_is_recorded_before_the_run_ends(self) -> None:
        (self.queue / "tasks").mkdir(parents=True, exist_ok=True)
        (self.queue / "tasks" / "t1.json").write_text(
            json.dumps({"task": "audit the repo"}), encoding="utf-8"
        )
        during: list[dict[str, object]] = []

        def fake_supervise(config: Config, task: str, attachments: object = ()) -> int:
            # The page following this task reads this record while the run is going: a record
            # written only at the end would hand over a conversation that is already over.
            during.append(json.loads((self.queue / "tasks" / "done" / "t1.json").read_text()))
            return 0

        config = replace(Config.from_env(), workspace=self.workspace)
        with mock.patch.object(console_runs, "supervise", side_effect=fake_supervise):
            run_id = console_runs.run_one(config, self.queue)
        self.assertEqual(len(during), 1)
        self.assertEqual(during[0]["run_id"], run_id)
        self.assertIn("started_at", during[0])
        after = json.loads((self.queue / "tasks" / "done" / "t1.json").read_text())
        self.assertEqual(after["run_id"], run_id)
        self.assertEqual(after["exit_code"], 0, "the outcome overwrites the start record")


class ChatStartsRunHttpTest(unittest.TestCase):
    """Over HTTP: the redirect that starts the chat, and the one that ends the wait."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir(parents=True)
        self.queue = Path(self._tmp.name) / "queue"
        self.queue.mkdir()
        open_catalog(self.workspace).close()
        with mock.patch.dict(os.environ, {"ORCH_QUEUE_DIR": str(self.queue)}):
            self.server = serve(self.workspace, "127.0.0.1", 0)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as response:
            page = response.read().decode("utf-8")
        self.token = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def _get(self, path: str):
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            return opener.open(f"http://127.0.0.1:{self.port}{path}", timeout=5)
        except urllib.error.HTTPError as error:
            return error

    def test_a_first_message_starts_the_run_and_lands_on_the_waiting_page(self) -> None:
        body = urllib.parse.urlencode({"task": "audit the repo", "csrf": self.token}).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/runs/new", data=body, method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            response = opener.open(request, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        self.assertEqual(response.status, 303)
        location = response.headers["Location"]
        self.assertTrue(location.startswith("/start/"), location)

        waiting = self._get(location)
        self.assertEqual(waiting.status, 200)
        self.assertIn(b"has not started it yet", waiting.read())

        task_id = location.split("/start/", 1)[1]
        done = self.queue / "tasks" / "done"
        done.mkdir(parents=True, exist_ok=True)
        (done / f"{task_id}.json").write_text(json.dumps({"run_id": "run-abc123"}))

        handed = self._get(location)
        self.assertEqual(handed.status, 303)
        self.assertEqual(handed.headers["Location"], "/chat/run-abc123")


if __name__ == "__main__":
    unittest.main()
