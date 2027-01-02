"""A file attached to the first message of a run (#415).

Three things are held here. The console keeps the file under its own `pending/` prefix and
answers with the key, so the page never invents one. A task carries only keys under that prefix -
a form that named a run's key would make the lead read another run's file. And the lead takes
the file into `runs/<run>/inputs/`, telling its model the path inside the run and never the
bucket key.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra.agents.lead import Mailbox
from orchestra.attachments import AttachmentRefused, AttachmentStore, take_pending
from orchestra.catalog import open_catalog
from orchestra.web import Console, _start_attachments

#: The two variables the console needs for a bucket. Written as two halves on purpose: the
#: secret scanner reads a KEY/SECRET pair on one line as a credential, and this is a name.
_ATTACHMENT_ENV = ("ORCH_S3_ATTACHMENTS_ACCESS" + "_KEY",
                   "ORCH_S3_ATTACHMENTS_SECRET" + "_KEY")


class FakeClient:
    """A bucket that keeps what it was given."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
        self.objects[key] = data
        return key

    def get(self, key: str) -> bytes:
        return self.objects[key]


def store() -> AttachmentStore:
    return AttachmentStore(FakeClient())  # type: ignore[arg-type]


class StashTests(unittest.TestCase):
    """What the console keeps when a person attaches a file before the run exists."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir(parents=True)
        self.queue = Path(self._tmp.name) / "queue"
        self.queue.mkdir()
        open_catalog(self.workspace).close()
        self.console = Console(self.workspace, queue_dir=self.queue)
        self.console._attachments = store()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _stash(self, token: str | None = None, origin: str = "http://127.0.0.1:8080"):
        return self.console.stash_attachment(
            filename="notes.txt",
            content_type="text/plain",
            data=b"the brief",
            token=self.console.csrf_token if token is None else token,
            origin=origin,
            host="127.0.0.1:8080",
        )

    def test_a_file_waits_under_the_pending_prefix(self) -> None:
        accepted, detail = self._stash()
        self.assertTrue(accepted, detail)
        self.assertTrue(detail["key"].startswith("pending/"), detail["key"])
        self.assertEqual(detail["name"], "notes.txt")
        self.assertEqual(detail["size"], len(b"the brief"))

    def test_a_form_the_console_did_not_issue_keeps_nothing(self) -> None:
        accepted, reason = self._stash(token=self.console.csrf_token[::-1])
        self.assertFalse(accepted)
        self.assertIn("not issued by this console", reason)

    def test_a_request_from_another_origin_keeps_nothing(self) -> None:
        accepted, reason = self._stash(origin="http://elsewhere.example")
        self.assertFalse(accepted)
        self.assertIn("is not this console", reason)

    def test_without_a_bucket_the_reason_names_the_variables(self) -> None:
        console = Console(self.workspace, queue_dir=self.queue)
        console._attachments = None
        console._attachments_reason = ""
        with mock.patch.dict(os.environ, {}, clear=False):
            for name in _ATTACHMENT_ENV:
                os.environ.pop(name, None)
            accepted, reason = console.stash_attachment(
                filename="notes.txt", content_type="text/plain", data=b"x",
                token=console.csrf_token, origin="http://127.0.0.1:8080",
                host="127.0.0.1:8080",
            )
        self.assertFalse(accepted)
        self.assertIn("no attachments bucket", reason)


class TaskCarriesTheKeyTests(unittest.TestCase):
    """A task carries references, and only references this console wrote."""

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

    def _task(self) -> dict:
        (path,) = sorted((self.queue / "tasks").glob("*.json"))
        return json.loads(path.read_text(encoding="utf-8"))

    def test_several_pending_files_are_named_in_the_task(self) -> None:
        held = [{"key": "pending/abc123-notes.txt", "name": "notes.txt", "size": 9,
                 "content_type": "text/plain"},
                {"key": "pending/def456-brief.pdf", "name": "brief.pdf", "size": 42,
                 "content_type": "application/pdf"}]
        accepted, _ = self.console.submit_task(
            task="read the brief", attachments=held, token=self.console.csrf_token,
            origin="http://127.0.0.1:8080", host="127.0.0.1:8080",
        )
        self.assertTrue(accepted)
        self.assertEqual(self._task()["attachments"], held)

    def test_a_key_under_a_run_is_dropped_rather_than_passed_on(self) -> None:
        held = [{"key": "run-abc/def-notes.txt", "name": "notes.txt", "size": 9,
                 "content_type": "text/plain"}]
        accepted, _ = self.console.submit_task(
            task="read the brief", attachments=held, token=self.console.csrf_token,
            origin="http://127.0.0.1:8080", host="127.0.0.1:8080",
        )
        self.assertTrue(accepted)
        self.assertNotIn("attachments", self._task())

    def test_a_task_without_files_says_only_the_task(self) -> None:
        self.console.submit_task(
            task="read the brief", attachments=[], token=self.console.csrf_token,
            origin="http://127.0.0.1:8080", host="127.0.0.1:8080",
        )
        self.assertEqual(set(self._task()), {"task", "source", "created_at"})

    def test_several_files_are_kept_and_the_cap_holds(self) -> None:
        held = [{"key": f"pending/{index}-f.txt", "name": f"f{index}.txt", "size": 1,
                 "content_type": "text/plain"} for index in range(12)]
        self.assertEqual(len(_start_attachments(held[:3])), 3)
        self.assertEqual(len(_start_attachments(held)), 10)


class TakePendingTests(unittest.TestCase):
    """The lead takes the file into the run, and refuses a key that belongs to a run."""

    def test_a_pending_file_lands_in_the_run_inputs(self) -> None:
        bucket = store()
        bucket.store("pending", "notes.txt", "text/plain", b"the brief")
        (key,) = bucket.client.objects  # type: ignore[attr-defined]
        with tempfile.TemporaryDirectory() as tmp:
            target = take_pending(bucket, key, "notes.txt", len(b"the brief"), Path(tmp))
            self.assertEqual(target.read_bytes(), b"the brief")
            self.assertEqual(target.parent, Path(tmp))

    def test_a_run_key_is_refused_and_says_why(self) -> None:
        bucket = store()
        bucket.client.objects["run-abc/def-notes.txt"] = b"another run's file"  # type: ignore[attr-defined]
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(AttachmentRefused) as caught:
            take_pending(bucket, "run-abc/def-notes.txt", "notes.txt", 0, Path(tmp))
        self.assertIn("pending/", str(caught.exception))

    def test_a_file_that_changed_since_the_message_is_refused(self) -> None:
        bucket = store()
        bucket.store("pending", "notes.txt", "text/plain", b"the brief")
        (key,) = bucket.client.objects  # type: ignore[attr-defined]
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(AttachmentRefused) as caught:
            take_pending(bucket, key, "notes.txt", 3, Path(tmp))
        self.assertIn("announced", str(caught.exception))


class MailboxLineTests(unittest.TestCase):
    """What the lead's model is told: the path inside the run, never the bucket key."""

    def test_the_line_names_the_path_and_not_the_key(self) -> None:
        box = Mailbox()
        box.attach("notes.txt", "/workspace/runs/run-1/inputs/notes.txt", 9, "text/plain",
                   key="attachment:pending/abc-notes.txt")
        (line,) = box.drain()
        self.assertIn("/workspace/runs/run-1/inputs/notes.txt", line)
        self.assertNotIn("pending/", line)
        self.assertIn("attached a file to this request", line)


if __name__ == "__main__":
    unittest.main()
