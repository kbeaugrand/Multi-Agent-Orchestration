"""Two-way talk with a running orchestrator, over a socket only the person can open."""

from __future__ import annotations

import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from orchestra.console_link import (
    ConsoleClient,
    ConsoleLinkError,
    ConsoleServer,
    decode,
    encode,
    peer_uid,
)


class FramingTest(unittest.TestCase):
    def test_a_message_is_one_json_line(self) -> None:
        self.assertEqual(encode({"type": "say", "text": "hi"}), b'{"text": "hi", "type": "say"}\n')

    def test_a_message_without_a_type_is_refused(self) -> None:
        with self.assertRaises(ConsoleLinkError):
            encode({"text": "hi"})

    def test_the_two_directions_have_different_vocabularies(self) -> None:
        with self.assertRaises(ConsoleLinkError):
            decode(b'{"type": "say"}', {"message", "answer", "approve", "deny"})
        with self.assertRaises(ConsoleLinkError):
            decode(b'{"type": "approve"}', {"say", "ask", "progress", "validate", "done"})

    def test_a_broken_line_is_refused_not_guessed(self) -> None:
        with self.assertRaises(ConsoleLinkError):
            decode(b"not json", {"say"})


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "no Unix domain sockets on this platform")
class ServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "runs" / "r1" / "console.sock"
        self.seen: list[dict] = []

        def handler(message: dict, session) -> None:
            self.seen.append(message)
            if message["type"] == "message":
                session.say(f"heard: {message['text']}")
            if message["type"] == "approve":
                session.send({"type": "done", "run": "r1", "status": "approved"})

        self.server = ConsoleServer(self.path, handler).open()

    def tearDown(self) -> None:
        self.server.close()
        self.tmp.cleanup()

    def _serve(self) -> threading.Thread:
        # The real loop, not one accept: a second attach has to be refused by a server
        # that is still accepting, which is exactly what the loop does.
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        return thread

    def test_the_socket_is_private_to_the_owner(self) -> None:
        self.assertEqual(self.server.mode, 0o600)

    def test_a_person_sends_and_the_orchestrator_answers(self) -> None:
        thread = self._serve()
        client = ConsoleClient(self.path).connect()
        self.addCleanup(client.close)
        client.send({"type": "message", "text": "what are you doing?"})
        self.assertEqual(client.receive(timeout=5)["text"], "heard: what are you doing?")
        thread.join(timeout=1)

    def test_an_approval_comes_back_as_a_done_message(self) -> None:
        thread = self._serve()
        client = ConsoleClient(self.path).connect()
        self.addCleanup(client.close)
        client.send({"type": "approve", "id": "v1"})
        self.assertEqual(client.receive(timeout=5)["status"], "approved")
        thread.join(timeout=1)

    def test_the_person_cannot_send_an_orchestrator_message(self) -> None:
        client = ConsoleClient(self.path).connect()
        self.addCleanup(client.close)
        with self.assertRaises(ConsoleLinkError):
            client.send({"type": "say", "text": "I am the orchestrator now"})

    def test_a_second_attach_is_refused(self) -> None:
        self._serve()
        first = ConsoleClient(self.path).connect()
        self.addCleanup(first.close)
        second = ConsoleClient(self.path).connect()
        self.addCleanup(second.close)
        answer = second.receive(timeout=5)
        self.assertIn("already attached", answer["text"])

    @unittest.skipUnless(hasattr(os, "getuid") and os.getuid() == 0, "needs root to test root")
    def test_root_may_attach_to_a_console_it_started(self) -> None:
        # The lead runs as the agent uid in its own container and the supervisor that started
        # it is root: the socket's mode keeps everyone else out, and root is the one process
        # that has to be able to watch the run it started.
        other = ConsoleServer(self.path, lambda message, session: None, expect_uid=os.getuid() + 1).open()
        self.addCleanup(other.close)
        thread = threading.Thread(target=other.serve_forever, daemon=True)
        thread.start()
        client = ConsoleClient(self.path).connect()
        self.addCleanup(client.close)
        self.assertIsNotNone(client)
        thread.join(timeout=1)

    @unittest.skipUnless(hasattr(os, "getuid"), "no uids on this platform")
    def test_a_peer_with_another_uid_is_refused(self) -> None:
        # Pretend the expected uid is someone else: the check is on the peer, not on us.
        other = ConsoleServer(self.path, lambda message, session: None, expect_uid=os.getuid() + 1).open()
        self.addCleanup(other.close)
        thread = threading.Thread(target=other.serve_forever, daemon=True)
        thread.start()
        client = ConsoleClient(self.path).connect()
        self.addCleanup(client.close)
        answer = client.receive(timeout=5)
        self.assertIn("not for your uid", answer["text"])
        thread.join(timeout=1)

    def test_a_missing_socket_is_a_clear_error(self) -> None:
        with self.assertRaises(ConsoleLinkError):
            ConsoleClient(Path(self.tmp.name) / "nope.sock").connect()


class RenderingTest(unittest.TestCase):
    def test_each_message_renders_as_one_readable_line(self) -> None:
        from orchestra.console_link import render

        self.assertEqual(render({"type": "say", "text": "hello"}), "hello")
        self.assertEqual(render({"type": "progress", "unit": "u1", "state": "running"}), "[u1] running")
        self.assertIn("(y / n)", render({"type": "ask", "id": "q1", "text": "which?", "choices": ["y", "n"]}))
        self.assertIn("sha256=abc", render(
            {"type": "validate", "id": "v1", "what": "install echo-local", "details": {"sha256": "abc"}}
        ))
        self.assertIn("done", render({"type": "done", "run": "r1", "status": "accepted"}))

    def test_a_typed_answer_becomes_the_message_the_orchestrator_expects(self) -> None:
        from orchestra.console_link import reply_for

        self.assertEqual(
            reply_for({"type": "ask", "id": "q1"}, "two files"),
            {"type": "answer", "id": "q1", "text": "two files"},
        )
        self.assertEqual(reply_for({"type": "validate", "id": "v1"}, "y"), {"type": "approve", "id": "v1"})
        self.assertEqual(reply_for({"type": "validate", "id": "v1"}, "non"), {"type": "deny", "id": "v1"})
        self.assertIsNone(reply_for({"type": "validate", "id": "v1"}, "maybe"))
        self.assertEqual(reply_for({"type": "say"}, "hello"), {"type": "message", "text": "hello"})


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "no Unix domain sockets on this platform")
class PeerTest(unittest.TestCase):
    @unittest.skipUnless(hasattr(os, "getuid"), "no uids on this platform")
    def test_the_peer_uid_is_ours_on_a_local_socket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.sock"
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(path))
            listener.listen(1)
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(str(path))
            connection, _ = listener.accept()
            try:
                self.assertEqual(peer_uid(connection), os.getuid())
            finally:
                connection.close()
                client.close()
                listener.close()


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "no Unix domain sockets on this platform")
class RefusalDoesNotKillTheConsoleTest(unittest.TestCase):
    """A caller that leaves before reading must not take the console down with it (#243).

    `sendall` raises when the peer has already closed - and a liveness probe does exactly that.
    An exception out of `accept_one` ended `serve_forever`, so one probe could leave a run's
    console link dead while the run was still going.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "runs" / "r1" / "console.sock"
        self.seen: list[dict] = []
        self.server = ConsoleServer(self.path, lambda message, session: self.seen.append(message)).open()
        self.addCleanup(self.server.close)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 1)

    def test_a_second_caller_that_closes_before_reading_leaves_the_console_alive(self) -> None:
        held = ConsoleClient(self.path).connect()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and self.server.session is None:
            time.sleep(0.01)
        # The refusal cannot be delivered: this caller is gone before it could read it.
        probe = ConsoleClient(self.path).connect()
        probe.close()
        time.sleep(0.2)
        self.assertTrue(self.thread.is_alive(), "the console loop died on a refused caller")
        held.close()
        time.sleep(0.2)
        # And the console still works: a real caller gets through afterwards.
        client = ConsoleClient(self.path).connect()
        self.addCleanup(client.close)
        client.send({"type": "message", "text": "still there?"})
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not self.seen:
            time.sleep(0.01)
        self.assertEqual(self.seen, [{"type": "message", "text": "still there?"}])
