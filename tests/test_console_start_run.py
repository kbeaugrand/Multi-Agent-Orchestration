"""Starting a run from Orchestra, and the loop that turns the task into one (#243).

Two things are held here. The console writes a task and nothing else - the image and the command
line belong to the deployment, and a page that could name them would be a page that describes
containers. And a form the console did not issue, or one that arrives from another origin, writes
nothing at all.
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
from pathlib import Path
from unittest import mock

from orchestra.catalog import open_catalog
from orchestra.config import Config
from orchestra.entrypoints import console_runs
from orchestra.web import Console, serve


class StartRunTest(unittest.TestCase):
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

    def _tasks(self) -> list[Path]:
        folder = self.queue / "tasks"
        return sorted(folder.glob("*.json")) if folder.is_dir() else []

    def test_a_task_is_written_and_says_only_the_task(self) -> None:
        accepted, task_id = self.console.submit_task(
            task="  audit   the sample repo  ", token=self.console.csrf_token,
            origin="http://127.0.0.1:8080", host="127.0.0.1:8080",
        )
        self.assertTrue(accepted)
        self.assertEqual(len(self._tasks()), 1)
        payload = json.loads(self._tasks()[0].read_text(encoding="utf-8"))
        self.assertEqual(payload["task"], "audit the sample repo")  # whitespace folded
        self.assertEqual(set(payload), {"task", "source", "created_at"})
        self.assertIn(task_id, self._tasks()[0].name)

    def test_a_form_the_console_did_not_issue_writes_nothing(self) -> None:
        for token in ("", "not-the-token"):
            accepted, reason = self.console.submit_task(
                task="do something", token=token, origin="", host="127.0.0.1:8080",
            )
            self.assertFalse(accepted)
            self.assertIn("reload the page", reason)
        self.assertEqual(self._tasks(), [])

    def test_a_request_from_another_origin_writes_nothing(self) -> None:
        accepted, reason = self.console.submit_task(
            task="do something", token=self.console.csrf_token,
            origin="http://evil.example", host="127.0.0.1:8080",
        )
        self.assertFalse(accepted)
        self.assertIn("not this console", reason)
        self.assertEqual(self._tasks(), [])

    def test_an_empty_or_enormous_task_is_refused(self) -> None:
        for task, expected in (("   ", "needs a task"), ("x" * 2001, "longer than 2000")):
            accepted, reason = self.console.submit_task(
                task=task, token=self.console.csrf_token, origin="", host="127.0.0.1:8080",
            )
            self.assertFalse(accepted)
            self.assertIn(expected, reason)
        self.assertEqual(self._tasks(), [])

    def test_a_console_without_a_queue_says_so(self) -> None:
        console = Console(self.workspace)
        accepted, reason = console.submit_task(
            task="do something", token=console.csrf_token, origin="", host="127.0.0.1:8080",
        )
        self.assertFalse(accepted)
        self.assertIn("no queue", reason)

    def test_the_page_carries_the_form_and_the_token(self) -> None:
        _, page = self.console.render("/")
        self.assertIn('action="/runs/new"', page)
        self.assertIn(f'value="{self.console.csrf_token}"', page)
        self.assertIn("one run runs at a time", page)
        # A console with no queue does not offer a form that could never work.
        _, plain = Console(self.workspace).render("/")
        self.assertNotIn('action="/runs/new"', plain)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is the answer, not a step to follow: the test wants to see the 303."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D102
        return None


class StartRunHttpTest(unittest.TestCase):
    """The POST itself, over HTTP: a redirect when accepted, a page with the reason when not."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir(parents=True)
        self.queue = Path(self._tmp.name) / "queue"
        self.queue.mkdir()
        open_catalog(self.workspace).close()
        # The server reads the queue from the environment, like the container does.
        with mock.patch.dict(os.environ, {"ORCH_QUEUE_DIR": str(self.queue)}):
            self.server = serve(self.workspace, "127.0.0.1", 0)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        # A browser reads the token out of the form it was served; the test does the same rather
        # than reaching into the console object.
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as response:
            page = response.read().decode("utf-8")
        self.token = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def _post(self, fields: dict[str, str], headers: dict[str, str] | None = None):
        body = urllib.parse.urlencode(fields).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/runs/new", data=body, method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded", **(headers or {})},
        )
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            return opener.open(request, timeout=5)
        except urllib.error.HTTPError as error:
            return error

    def _written(self) -> list[Path]:
        folder = self.queue / "tasks"
        return sorted(folder.glob("*.json")) if folder.is_dir() else []

    def test_a_post_with_the_token_is_accepted_and_redirects(self) -> None:
        response = self._post({"task": "audit the repo", "csrf": self.token})
        self.assertEqual(response.status, 303)
        self.assertTrue(response.headers["Location"].startswith("/start/"))
        self.assertEqual(len(self._written()), 1)
        self.assertEqual(json.loads(self._written()[0].read_text())["task"], "audit the repo")

    def test_a_post_from_another_origin_is_refused_with_a_reason(self) -> None:
        response = self._post(
            {"task": "audit the repo", "csrf": self.token},
            {"Origin": "http://evil.example"},
        )
        self.assertEqual(response.status, 400)
        self.assertIn(b"not this console", response.read())
        self.assertEqual(self._written(), [])

    def test_a_post_without_the_token_is_refused(self) -> None:
        response = self._post({"task": "audit the repo"})
        self.assertEqual(response.status, 400)
        self.assertIn(b"reload the page", response.read())
        self.assertEqual(self._written(), [])


class ConsoleRunsLoopTest(unittest.TestCase):
    """The loop that turns a task into a run: one at a time, and never twice."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.queue = self.root / "queue"
        (self.queue / "tasks").mkdir(parents=True)
        self.config = replace(Config.from_env(), workspace=self.root / "workspace")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _task(self, name: str, payload: object) -> Path:
        path = self.queue / "tasks" / f"{name}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_a_task_becomes_one_run_and_is_recorded(self) -> None:
        self._task("t1", {"task": "audit the repo"})
        seen: list[tuple[str, str]] = []

        def fake_supervise(config: Config, task: str, attachments: object = ()) -> int:
            seen.append((config.run_id, task))
            return 0

        with mock.patch.object(console_runs, "supervise", side_effect=fake_supervise):
            run_id = console_runs.run_one(self.config, self.queue)
        self.assertIsNotNone(run_id)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][1], "audit the repo")
        self.assertTrue(seen[0][0].startswith("run-"))
        done = json.loads((self.queue / "tasks" / "done" / "t1.json").read_text())
        self.assertEqual(done["run_id"], seen[0][0])
        self.assertEqual(done["exit_code"], 0)
        # The task is gone from the inbox and nothing is left half-claimed.
        self.assertEqual(list((self.queue / "tasks").glob("*.json")), [])
        self.assertEqual(list((self.queue / "tasks").glob("*.running")), [])

    def test_a_file_attached_to_the_task_reaches_the_run(self) -> None:
        """The task's references are handed to the run, not read here (#415)."""
        held = [{"key": "pending/abc-notes.txt", "name": "notes.txt", "size": 9,
                 "content_type": "text/plain"}]
        self._task("t1", {"task": "read the brief", "attachments": held})
        seen: list[list] = []

        def fake_supervise(config: Config, task: str, attachments: object = ()) -> int:
            seen.append(list(attachments))  # type: ignore[arg-type]
            return 0

        with mock.patch.object(console_runs, "supervise", side_effect=fake_supervise):
            console_runs.run_one(self.config, self.queue)
        self.assertEqual(seen, [held])

    def test_an_empty_inbox_runs_nothing(self) -> None:
        self.assertIsNone(console_runs.run_one(self.config, self.queue))

    def test_a_task_that_is_not_json_is_recorded_not_run(self) -> None:
        (self.queue / "tasks" / "bad.json").write_text("{not json", encoding="utf-8")
        with mock.patch.object(console_runs, "supervise") as supervise:
            self.assertIsNone(console_runs.run_one(self.config, self.queue))
        supervise.assert_not_called()
        done = json.loads((self.queue / "tasks" / "done" / "bad.json").read_text())
        self.assertIn("not valid JSON", done["error"])

    def test_a_task_that_names_nothing_is_refused(self) -> None:
        self._task("empty", {"task": "   "})
        with mock.patch.object(console_runs, "supervise") as supervise:
            self.assertIsNone(console_runs.run_one(self.config, self.queue))
        supervise.assert_not_called()

    def test_a_run_that_raises_does_not_stop_the_loop(self) -> None:
        self._task("t1", {"task": "audit the repo"})
        with mock.patch.object(console_runs, "supervise", side_effect=RuntimeError("boom")):
            run_id = console_runs.run_one(self.config, self.queue)
        self.assertIsNotNone(run_id)
        done = json.loads((self.queue / "tasks" / "done" / "t1.json").read_text())
        self.assertIn("boom", done["error"])

    def test_the_claim_is_a_rename_so_two_loops_cannot_take_one_task(self) -> None:
        self._task("t1", {"task": "audit the repo"})
        first = console_runs.take(self.queue)
        second = console_runs.take(self.queue)
        self.assertIsNotNone(first)
        self.assertIsNone(second, "the same task was handed to two loops")

    def test_no_queue_is_a_clear_refusal(self) -> None:
        config = replace(self.config, queue_dir="")
        self.assertEqual(console_runs.serve(config, once=True), 2)
