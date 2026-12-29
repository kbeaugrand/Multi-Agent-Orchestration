"""The console conversation survives a detach.

A person attaches, reads, detaches, comes back - and used to find an empty screen: the
conversation lived only in the socket. The transcript is the same conversation on disk,
replayed on attach as one `history` message, so a replayed question can never be mistaken
for a live one. Every failure of the transcript is swallowed: it must never be the reason
a run stops talking.
"""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from orchestra.console_link import ConsoleClient, ConsoleServer, Transcript, render


class TranscriptFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "console.log"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_both_directions_are_written_in_order(self) -> None:
        transcript = Transcript(self.path)
        transcript.append("orchestrator", {"type": "say", "text": "starting"})
        transcript.append("person", {"type": "message", "text": "hello"})
        entries = transcript.entries()
        self.assertEqual([entry["from"] for entry in entries], ["orchestrator", "person"])
        self.assertEqual(entries[1]["message"]["text"], "hello")
        self.assertIn("at", entries[0])

    def test_a_half_written_line_is_skipped(self) -> None:
        transcript = Transcript(self.path)
        transcript.append("person", {"type": "message", "text": "first"})
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write('{"at": 1, "from": "person", "mess')  # killed mid-write
        self.assertEqual(len(transcript.entries()), 1)

    def test_a_transcript_that_cannot_be_written_is_not_an_error(self) -> None:
        transcript = Transcript(Path(self._tmp.name) / "missing-dir" / "console.log")
        transcript.append("person", {"type": "message", "text": "x"})  # must not raise
        self.assertEqual(transcript.entries(), [])


class AttachTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self._tmp.name) / "runs" / "r1"
        self.run_dir.mkdir(parents=True)
        self.socket = self.run_dir / "console.sock"
        self.handler = mock.Mock()
        self.server = ConsoleServer(self.socket, self.handler).open()
        self.addCleanup(self.server.close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _attach(self) -> ConsoleClient:
        client = ConsoleClient(self.socket).connect()
        self.addCleanup(client.close)
        return client

    def _wait_for_session(self, timeout: float = 5.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.server.session is not None:
                return
            time.sleep(0.01)
        raise AssertionError("nobody attached")

    def test_the_conversation_is_on_disk_next_to_the_socket(self) -> None:
        client = self._attach()
        self._wait_for_session()
        client.send({"type": "message", "text": "audit the repo"})
        time.sleep(0.2)
        self.server.notify({"type": "say", "text": "on it"})
        time.sleep(0.2)
        transcript = Transcript(self.run_dir / "console.log")
        entries = transcript.entries()
        self.assertEqual([entry["from"] for entry in entries], ["person", "orchestrator"])
        self.assertEqual(entries[0]["message"]["text"], "audit the repo")
        self.assertEqual(entries[1]["message"]["text"], "on it")

    def test_a_second_attach_sees_what_was_said_before(self) -> None:
        first = self._attach()
        self._wait_for_session()
        first.send({"type": "message", "text": "audit the repo"})
        time.sleep(0.2)
        self.server.notify({"type": "say", "text": "on it"})
        time.sleep(0.2)
        first.close()
        deadline = time.time() + 5
        while self.server.session is not None and time.time() < deadline:
            time.sleep(0.01)

        second = self._attach()
        history = second.receive(timeout=5)
        assert history is not None
        self.assertEqual(history["type"], "history")
        printed = render(history)
        self.assertIn("you: audit the repo", printed)
        self.assertIn("on it", printed)

    def test_a_replayed_question_is_history_not_a_prompt(self) -> None:
        transcript = Transcript(self.run_dir / "console.log")
        transcript.append("orchestrator", {"type": "ask", "id": "q1", "text": "which repo?", "choices": []})
        client = self._attach()
        message = client.receive(timeout=5)
        assert message is not None
        self.assertEqual(message["type"], "history")
        # `_talk` prompts only on a live ask or validate; history never is one.
        self.assertNotIn(message["type"], {"ask", "validate"})
        self.assertIn("which repo?", render(message))

    def test_a_person_message_still_reaches_the_handler(self) -> None:
        client = self._attach()
        self._wait_for_session()
        client.send({"type": "message", "text": "hello"})
        deadline = time.time() + 5
        while not self.handler.called and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.handler.call_args.args[0]["text"], "hello")


class FailureTest(unittest.TestCase):
    def test_an_unwritable_transcript_does_not_stop_the_conversation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "runs" / "r1"
            run_dir.mkdir(parents=True)
            socket_path = run_dir / "console.sock"
            server = ConsoleServer(socket_path, mock.Mock()).open()
            self.addCleanup(server.close)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            # A real transcript pointed at a directory that does not exist: every write
            # fails, and the conversation has to carry on regardless.
            server.transcript = Transcript(Path(tmp) / "gone" / "console.log")
            client = ConsoleClient(socket_path).connect()
            self.addCleanup(client.close)
            deadline = time.time() + 5
            while server.session is None and time.time() < deadline:
                time.sleep(0.01)
            # notify would raise if the transcript's failure escaped.
            server.notify({"type": "say", "text": "still here"})


if __name__ == "__main__":
    unittest.main()
