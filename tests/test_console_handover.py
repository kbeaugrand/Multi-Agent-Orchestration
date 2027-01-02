"""The whole handover: a first message on the front door becomes a conversation (#362).

Every slice of the chat work ended with the same sentence in its review - the pieces are tested,
the handover between them is not. Each part had its own test: `submit_task` writes a task,
`console_runs.run_one` turns it into a run, `/start/<task>` waits for the run id, `/chat/<run>`
shows the conversation. Nothing exercised the chain, and the owner found a real defect in exactly
that seam: the task inbox volume was never prepared, so the first message answered "Permission
denied" on a stack that had never run.

The one boundary that stays stubbed here is the container start: `supervise` is replaced by a
function that writes the transcript and the socket a lead would write. Docker is not available in
the environment this was written in, and the compose CI job is what proves the stack starts.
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
from orchestra.web import serve


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is the answer, not a step to follow: the test wants to see the 303."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D102
        return None


class HandoverTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True)
        self.queue = self.root / "queue"
        self.queue.mkdir()
        open_catalog(self.workspace).close()
        with mock.patch.dict(os.environ, {"ORCH_QUEUE_DIR": str(self.queue)}):
            self.server = serve(self.workspace, "127.0.0.1", 0)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.config = replace(Config.from_env(), workspace=self.workspace,
                              queue_dir=self.queue)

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

    def _token(self) -> str:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as response:
            page = response.read().decode("utf-8")
        return page.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    def _post_first_message(self, said: str):
        body = urllib.parse.urlencode({"task": said, "csrf": self._token()}).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/runs/new", data=body, method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            return opener.open(request, timeout=5)
        except urllib.error.HTTPError as error:
            return error

    def test_a_first_message_becomes_the_conversation_it_started(self) -> None:
        said = "audit the sample repository"
        response = self._post_first_message(said)
        self.assertEqual(response.status, 303)
        location = response.headers["Location"]
        self.assertTrue(location.startswith("/start/"), location)
        task_id = location.split("/start/", 1)[1]

        # The task the console wrote is what the supervisor loop takes: this is the seam.
        task_file = self.queue / "tasks" / f"{task_id}.json"
        self.assertTrue(task_file.is_file(), "the console must leave a task the loop can take")
        self.assertEqual(json.loads(task_file.read_text(encoding="utf-8"))["task"], said)

        # The waiting page is honest before the run exists.
        waiting = self._get(location)
        self.assertEqual(waiting.status, 200)
        self.assertIn(b"has not started it yet", waiting.read())

        written: list[str] = []

        def fake_supervise(config: Config, task: str, attachments: object = ()) -> int:
            """What a lead does, and the only thing stubbed: no container is started here."""
            written.append(task)
            run_dir = config.workspace / "runs" / str(config.run_id)
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "console.sock").write_text("", encoding="utf-8")
            (run_dir / "console.log").write_text(
                "\n".join([
                    json.dumps({"at": 1767270000.0, "from": "person",
                                "message": {"type": "message", "text": said}}),
                    json.dumps({"at": 1767270009.0, "from": "orchestrator",
                                "message": {"type": "say",
                                            "text": "I started with the tests"}}),
                ]) + "\n",
                encoding="utf-8",
            )
            return 0

        with mock.patch.object(console_runs, "supervise", side_effect=fake_supervise):
            run_id = console_runs.run_one(self.config, self.queue)
        self.assertIsNotNone(run_id)
        self.assertEqual(written, [said], "the supervisor runs the message the person sent")

        # The waiting page hands over the moment the run id exists.
        handed = self._get(location)
        self.assertEqual(handed.status, 303)
        self.assertEqual(handed.headers["Location"], f"/chat/{run_id}")

        # And the conversation shows what the run wrote, with a composer, because it has a console.
        with self._get(f"/chat/{run_id}") as page:
            body = page.read().decode("utf-8")
        self.assertEqual(page.status, 200)
        self.assertIn('<div class="msg me">', body)
        self.assertIn(said, body)
        self.assertIn("I started with the tests", body)
        self.assertIn('class="composer sticky"', body)
        self.assertIn(f'action="/chat/{run_id}"', body)

    def test_a_refused_task_is_reported_where_the_person_is_waiting(self) -> None:
        response = self._post_first_message("audit the sample repository")
        task_id = response.headers["Location"].split("/start/", 1)[1]
        with mock.patch.object(console_runs, "supervise", side_effect=RuntimeError("no image")):
            console_runs.run_one(self.config, self.queue)
        page = self._get(f"/start/{task_id}")
        self.assertEqual(page.status, 200)
        body = page.read().decode("utf-8")
        self.assertIn("no image", body, "the person reads the reason, not a blank wait")
        self.assertNotIn("has not started it yet", body)


if __name__ == "__main__":
    unittest.main()
