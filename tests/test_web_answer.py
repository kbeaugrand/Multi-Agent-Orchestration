"""Answering a conversation from the page (#243, slice 3).

The console talks to the run the way `orchestra chat` does: the same socket, the same
messages. A second transport would be a second set of rules, and the run would have two
conversations with one person in them.
"""

from __future__ import annotations

import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from orchestra.console_link import ConsoleServer, Transcript
from orchestra.web import Console

HOST = "127.0.0.1:8080"


class AnswerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name) / "workspace"
        self.run_dir = self.workspace / "runs" / "r1"
        self.run_dir.mkdir(parents=True)
        self.console = Console(self.workspace)
        self.seen: list[dict] = []
        self.server: ConsoleServer | None = None
        self.thread: threading.Thread | None = None

    def listen(self) -> None:
        """A real console server: the peer check, the transcript and the one seat are the test."""
        def handler(message: dict, session) -> None:
            self.seen.append(message)

        self.server = ConsoleServer(self.run_dir / "console.sock", handler).open()
        self.addCleanup(self.server.close)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 1)

    def received(self, timeout: float = 3.0) -> list[dict]:
        """The handler runs in the server's thread: wait for it instead of racing it."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self.seen:
            time.sleep(0.01)
        return self.seen

    def say(self, text: str, *, token: str | None = None, origin: str = "") -> tuple[bool, str]:
        return self.console.submit_message(
            run_id="r1",
            text=text,
            token=self.console.csrf_token if token is None else token,
            origin=origin,
            host=HOST,
        )

    def test_a_message_reaches_the_run_that_owns_the_socket(self) -> None:
        self.listen()
        accepted, detail = self.say("  what are you   doing?  ")
        self.assertTrue(accepted, detail)
        self.assertEqual(detail, "what are you doing?")
        self.assertEqual(self.received(), [{"type": "message", "text": "what are you doing?"}])

    def test_a_question_is_answered_by_naming_it(self) -> None:
        # The lead is waiting on an id. A plain message would leave it waiting while the person
        # believes they answered, so the answer carries the question's own id.
        Transcript(self.run_dir / "console.log").append(
            "lead", {"type": "ask", "id": "q-7", "text": "install MCP server playwright?"}
        )
        self.listen()
        accepted, detail = self.say("yes, install it")
        self.assertTrue(accepted, detail)
        self.assertEqual(
            self.received(), [{"type": "answer", "id": "q-7", "text": "yes, install it"}]
        )

    def test_a_message_after_the_answer_is_a_message_again(self) -> None:
        transcript = Transcript(self.run_dir / "console.log")
        transcript.append("lead", {"type": "ask", "id": "q-7", "text": "install playwright?"})
        transcript.append("person", {"type": "answer", "id": "q-7", "text": "yes"})
        self.listen()
        self.say("and now something else")
        self.assertEqual(self.received()[0]["type"], "message")

    def test_a_form_the_console_did_not_issue_is_refused(self) -> None:
        self.listen()
        accepted, detail = self.say("hello", token=self.console.csrf_token + "-wrong")
        self.assertFalse(accepted)
        self.assertIn("not issued by this console", detail)
        self.assertEqual(self.seen, [])

    def test_a_foreign_origin_is_refused(self) -> None:
        self.listen()
        accepted, detail = self.say("hello", origin="http://attacker.example")
        self.assertFalse(accepted)
        self.assertIn("not this console", detail)
        self.assertEqual(self.seen, [])

    def test_its_own_origin_is_accepted(self) -> None:
        self.listen()
        accepted, detail = self.say("hello", origin=f"http://{HOST}")
        self.assertTrue(accepted, detail)

    def test_an_empty_message_is_refused(self) -> None:
        self.listen()
        accepted, detail = self.say("   \n  ")
        self.assertFalse(accepted)
        self.assertIn("needs something to say", detail)

    def test_an_enormous_message_is_refused(self) -> None:
        self.listen()
        accepted, detail = self.say("x" * 4001)
        self.assertFalse(accepted)
        self.assertIn("4000", detail)

    def test_a_run_without_a_console_says_so(self) -> None:
        accepted, detail = self.say("hello")
        self.assertFalse(accepted)
        self.assertIn("no console", detail)

    def test_a_run_that_never_had_a_console_has_no_conversation_to_show(self) -> None:
        # 404 rather than an empty page: a run with no console never had a conversation, and
        # pretending otherwise would put a form on a page that cannot deliver anything.
        status, _html = self.console.render("/chat/r1")
        self.assertEqual(status, 404)

    def test_the_form_is_on_the_page_when_the_run_has_a_console(self) -> None:
        Transcript(self.run_dir / "console.log").append(
            "lead", {"type": "say", "text": "ready when you are"}
        )
        self.listen()
        status, html = self.console.render("/chat/r1")
        self.assertEqual(status, 200)
        self.assertIn('action="/chat/r1"', html)
        self.assertIn('name="csrf"', html)
        self.assertIn("one of them holds it at a", html)


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "no Unix domain sockets on this platform")
class OneSeatTest(unittest.TestCase):
    """The console has one seat: a message sent while a terminal holds it is queued, not lost."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name) / "workspace"
        self.run_dir = self.workspace / "runs" / "r1"
        self.run_dir.mkdir(parents=True)
        self.console = Console(self.workspace)
        self.seen: list[dict] = []
        self.server = ConsoleServer(
            self.run_dir / "console.sock", lambda message, session: self.seen.append(message)
        ).open()
        self.addCleanup(self.server.close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.close)

    def _attach_a_terminal(self):
        from orchestra.console_link import ConsoleClient

        held = ConsoleClient(self.run_dir / "console.sock").connect()
        self.addCleanup(held.close)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and self.server.session is None:
            time.sleep(0.01)
        self.assertIsNotNone(self.server.session, "the terminal never attached")
        return held

    def test_a_terminal_holding_the_seat_is_reported_and_the_message_is_not_claimed(self) -> None:
        # The server serves one person at a time. Saying "sent" while the terminal holds the
        # seat would be a lie the person cannot check, so the page reads the refusal and shows it.
        self._attach_a_terminal()
        accepted, detail = self.console.submit_message(
            run_id="r1", text="hello", token=self.console.csrf_token, origin="", host=HOST
        )
        self.assertFalse(accepted)
        self.assertIn("already attached", detail)
        self.assertEqual(self.seen, [])


if __name__ == "__main__":
    unittest.main()
