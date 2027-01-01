"""Answering a conversation from the page (#243, slice 3).

The console talks to the run the way `orchestra chat` does: the same socket, the same
messages. A second transport would be a second set of rules, and the run would have two
conversations with one person in them.
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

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

    def test_a_console_without_a_queue_cannot_continue_a_conversation(self) -> None:
        # With a queue this message starts the next run of the conversation (#379); without
        # one there is nothing to queue into, and the refusal says that rather than claiming
        # the run took the message.
        accepted, detail = self.say("hello")
        self.assertFalse(accepted)
        self.assertIn("no queue", detail)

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


class McpApprovalSignatureTest(unittest.TestCase):
    """The console signs an MCP approval, because it is the one that saw the person click (#260).

    The lead reads the outcome and holds no key: a request it wrote itself would be unsigned, and
    the publisher refuses those. That is the difference between "the lead may ask" and "the lead
    may install".
    """

    KEY = "console-" + "signing-key-for-the-test"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name) / "workspace"
        self.run_dir = self.workspace / "runs" / "r1"
        self.run_dir.mkdir(parents=True)
        self.requests = Path(self._tmp.name) / "requests"
        self.console = Console(self.workspace)
        self.seen: list[dict] = []
        patcher = mock.patch.dict(
            os.environ,
            {"ORCH_MCP_REQUESTS": str(self.requests), "ORCH_MCP_REQUESTS_KEY": self.KEY},
            clear=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def listen(self) -> None:
        from orchestra.console_link import ConsoleServer

        def handler(message: dict, session) -> None:
            self.seen.append(message)

        self.server = ConsoleServer(self.run_dir / "console.sock", handler).open()
        self.addCleanup(self.server.close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def ask_install(self, **details) -> None:
        from orchestra.console_link import Transcript

        payload = {
            "type": "validate",
            "id": "mcp-install-filesystem-workspace",
            "what": "install MCP server filesystem-workspace",
            "details": {
                "server": "filesystem-workspace",
                "package": "@modelcontextprotocol/server-filesystem",
                "version": "2.6.0",
                "sha256": "abc123",
                # The id the lead will wait on: the console signs under it, so the outcome the lead
                # reads is the one for the question it asked.
                "request_id": "filesystem-workspace-asked-1",
                **details,
            },
        }
        Transcript(self.run_dir / "console.log").append("lead", payload)

    def say(self, text: str) -> tuple[bool, str]:
        return self.console.submit_message(
            run_id="r1", text=text, token=self.console.csrf_token, origin="", host=HOST,
        )

    def await_seen(self) -> list[dict]:
        """Wait for the answer to land on the socket; the console writes it asynchronously."""
        deadline = time.monotonic() + 5
        while not self.seen and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.seen

    def written(self) -> list[dict]:
        if not self.requests.is_dir():
            return []
        return [json.loads(path.read_text(encoding="utf-8")) for path in self.requests.glob("*.json")]

    def test_an_approval_writes_a_request_the_publisher_can_verify(self) -> None:
        from orchestra import mcp as mcpmod

        self.ask_install()
        self.listen()
        accepted, detail = self.say("yes")
        self.assertTrue(accepted, detail)
        written = self.written()
        self.assertEqual(len(written), 1)
        request = written[0]
        self.assertEqual(request["server"], "filesystem-workspace")
        self.assertEqual(request["package"], "@modelcontextprotocol/server-filesystem")
        self.assertEqual(request["version"], "2.6.0")
        self.assertEqual(request["approved_by"], "user")
        self.assertEqual(request["request_id"], "filesystem-workspace-asked-1")
        # The signature is the point: without it the publisher would refuse this request.
        self.assertTrue(mcpmod.verify_request(request, self.KEY))
        # And the shape is the lead's own: one builder, so a field cannot be written by one
        # component and missing from the other.
        self.assertEqual(
            set(request) - {"signature"},
            set(
                mcpmod.request_payload(
                    server="s", package="p", version="1", manifest_sha256="h"
                )
            ),
        )
        # And the approval still reaches the lead, as the link protocol spells it.
        seen = self.await_seen()
        self.assertEqual(seen[0]["type"], "approve")
        self.assertEqual(seen[0]["id"], "mcp-install-filesystem-workspace")

    def test_a_denial_writes_nothing(self) -> None:
        self.ask_install()
        self.listen()
        self.say("no")
        self.assertEqual(self.written(), [])

    def test_an_approval_of_something_else_writes_nothing(self) -> None:
        from orchestra.console_link import Transcript

        Transcript(self.run_dir / "console.log").append(
            "lead", {"type": "validate", "id": "v1", "what": "publish the page", "details": {}}
        )
        self.listen()
        self.say("yes")
        self.assertEqual(self.written(), [])

    def test_without_a_key_no_request_is_written(self) -> None:
        # An unsigned request would be refused by the publisher, so writing one would only produce
        # a refusal the person did not cause.
        with mock.patch.dict(os.environ, {"ORCH_MCP_REQUESTS_KEY": ""}, clear=False):
            self.ask_install()
            self.listen()
            accepted, detail = self.say("yes")
        self.assertTrue(accepted, detail)
        self.assertEqual(self.written(), [])
