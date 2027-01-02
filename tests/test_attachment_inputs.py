"""A shared file reaching a run's inputs, and the run reading nothing else (#372, slice 3)."""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from orchestra.attachments import AttachmentRefused, AttachmentStore, take_attachment
from orchestra.console_link import ConsoleServer, Transcript
from orchestra.web import Console


class FakeBucket:
    """A store that serves what it was given, by key."""

    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        self.objects = dict(objects or {})
        self.fetched: list[str] = []

    def get(self, key: str) -> bytes:
        self.fetched.append(key)
        return self.objects[key]

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
        self.objects[key] = data
        return key


def bucket(objects: dict[str, bytes]) -> AttachmentStore:
    return AttachmentStore(FakeBucket(objects))  # type: ignore[arg-type]


class TakeAttachmentTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.inputs = Path(self._tmp.name) / "runs" / "run-1" / "inputs"

    def take(self, key: str, size: int, objects: dict[str, bytes] | None = None,
             run_id: str = "run-1") -> Path:
        store = bucket(objects if objects is not None else {key: b"\x89PNG"})
        return take_attachment(store, run_id, key, "shot.png", size, self.inputs)

    def test_a_file_lands_in_the_run_s_inputs_under_its_own_name(self):
        target = self.take("run-1/abc123-shot.png", 4, {"run-1/abc123-shot.png": b"\x89PNG"})
        self.assertEqual(target, self.inputs / "abc123-shot.png")
        self.assertEqual(target.read_bytes(), b"\x89PNG")

    def test_a_key_from_another_run_is_refused_by_name(self):
        # The console builds the key, but a run that trusted a key from a message could be
        # handed another run's prefix, which is what the per-run prefixes exist to prevent.
        with self.assertRaises(AttachmentRefused) as caught:
            self.take("run-2/abc123-secret.png", 4, {"run-2/abc123-secret.png": b"\x89PNG"})
        self.assertIn("another run", str(caught.exception))
        self.assertFalse(self.inputs.exists())

    def test_a_file_that_is_not_the_size_it_was_announced_is_refused(self):
        with self.assertRaises(AttachmentRefused) as caught:
            self.take("run-1/abc-shot.png", 999, {"run-1/abc-shot.png": b"\x89PNG"})
        self.assertIn("announced", str(caught.exception))
        self.assertFalse(self.inputs.exists())

    def test_two_files_with_one_name_do_not_overwrite_each_other(self):
        first = self.take("run-1/a-shot.png", 4, {"run-1/a-shot.png": b"\x89PNG"})
        second = self.take("run-1/b-shot.png", 4, {"run-1/b-shot.png": b"\x89PNG"})
        self.assertNotEqual(first, second)
        self.assertTrue(first.exists() and second.exists())


class ConsoleTellsTheRunTest(unittest.TestCase):
    """The console says it in the conversation, and tells a listening run."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name) / "workspace"
        self.run_dir = self.workspace / "runs" / "r1"
        self.run_dir.mkdir(parents=True)
        Transcript(self.run_dir / "console.log").append(
            "person", {"type": "message", "text": "here is a screenshot"}
        )
        self.seen: list[dict] = []
        self.server = ConsoleServer(
            self.run_dir / "console.sock", lambda message, session: self.seen.append(message)
        ).open()
        self.addCleanup(self.server.close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: None)

        class Store:
            def store(self, run_id: str, name: str, content_type: str, data: bytes):
                from orchestra.attachments import Attachment

                return Attachment(key=f"{run_id}/id-{name}", name=name, size=len(data),
                                  content_type=content_type)

        self.console = Console(self.workspace, attachments=Store())

    def test_the_run_is_told_and_the_conversation_records_it(self):
        accepted, detail = self.console.attach(
            run_id="r1", filename="shot.png", content_type="image/png", data=b"\x89PNG",
            token=self.console.csrf_token, origin="", host="127.0.0.1:8080",
        )
        self.assertTrue(accepted, detail)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not self.seen:
            time.sleep(0.01)
        self.assertEqual(self.seen[0]["type"], "attachment")
        self.assertEqual(self.seen[0]["key"], "r1/id-shot.png")
        turns = [json.loads(line)["message"]
                 for line in (self.run_dir / "console.log").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(turns[-1]["type"], "attachment")


class LeadTakesItTest(unittest.TestCase):
    """The lead, told by the console, puts the file in the run's inputs."""

    def setUp(self) -> None:
        from orchestra.agents.lead import Lead
        from orchestra.observability import EventLog
        from orchestra.registry import Registry

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        (self.workspace / "runs" / "r1").mkdir(parents=True)
        self.registry = Registry(root / "registry.sqlite", "r1")
        self.addCleanup(self.registry.close)
        self.lead = Lead.__new__(Lead)
        self.lead.registry = self.registry
        self.lead.log = EventLog(self.workspace / "runs" / "r1" / "events.jsonl")
        self.lead.run_dir = "runs/r1"
        self.lead.console = None
        self.lead.responder = None
        self.lead.config = type("C", (), {"run_id": "r1", "workspace": self.workspace})()

    def tell(self, message: dict) -> None:
        self.lead._on_person(message, None)  # noqa: SLF001 - the entry point the socket calls

    def test_a_shared_file_is_in_the_run_s_inputs(self):
        from unittest import mock

        store = bucket({"r1/abc-shot.png": b"\x89PNG"})
        with mock.patch("orchestra.attachments.AttachmentStore.from_env", return_value=store):
            self.tell({"type": "attachment", "key": "r1/abc-shot.png", "name": "shot.png",
                       "size": 4})
        target = self.workspace / "runs" / "r1" / "inputs" / "abc-shot.png"
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), b"\x89PNG")
        events = (self.workspace / "runs" / "r1" / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("abc-shot.png", events)
        self.assertNotIn("attachment_refused", events)

    def test_a_key_from_another_run_is_refused_and_nothing_is_written(self):
        from unittest import mock

        store = bucket({"r2/abc-shot.png": b"\x89PNG"})
        with mock.patch("orchestra.attachments.AttachmentStore.from_env", return_value=store):
            self.tell({"type": "attachment", "key": "r2/abc-shot.png", "name": "shot.png",
                       "size": 4})
        self.assertFalse((self.workspace / "runs" / "r1" / "inputs").exists())
        events = (self.workspace / "runs" / "r1" / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("attachment_refused", events)
        self.assertIn("another run", events)
