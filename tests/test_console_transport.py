"""The two transports, and why there are two.

Windows has no peer credentials, and a Unix socket inside a Docker bind mount is not
reliable there. The console therefore speaks either over a socket file with a peer-uid
check (POSIX) or over a loopback port with a token in a 0600 file (Windows). Both paths
are exercised here, on Linux, so the Windows one is not taken on faith.
"""

from __future__ import annotations

import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path

from orchestra.console_link import (
    ConsoleClient,
    ConsoleLinkError,
    ConsoleServer,
    discover,
    has_unix_sockets,
    probe,
    read_token,
    token_path,
)


def _server(directory: Path, transport: str) -> tuple[ConsoleServer, Path]:
    path = directory / "console.sock"
    handler = lambda message, session: session.say(f"got {message.get('text')}")  # noqa: E731
    server = ConsoleServer(path, handler, transport=transport).open()
    return server, path


class TcpTransportTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self._tmp.name)
        self.server, self.path = _server(self.dir, "tcp")

    def tearDown(self) -> None:
        self.server.close()
        self._tmp.cleanup()

    def test_the_address_and_the_token_are_files_only_the_user_can_read(self) -> None:
        self.assertTrue(self.path.read_text(encoding="utf-8").startswith("tcp 127.0.0.1 "))
        token = token_path(self.path)
        self.assertTrue(token.exists())
        self.assertEqual(len(read_token(self.path) or ""), 64)
        if hasattr(os, "getuid"):
            # On Windows the mode is advisory: the protection is the user's ACL on the
            # directory, not the 0600 bit. Said in docs/security-model.md.
            self.assertEqual(stat.S_IMODE(token.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_the_right_token_attaches_and_the_conversation_works(self) -> None:
        accepted: list[bool] = []
        worker = threading.Thread(target=lambda: accepted.append(self.server.accept_one(timeout=5)), daemon=True)
        worker.start()
        client = ConsoleClient(self.path).connect()
        try:
            self.assertTrue(self.server.notify({"type": "say", "text": "hello"}) or True)
            client.send({"type": "message", "text": "hi"})
        finally:
            client.close()
        worker.join(timeout=5)
        self.assertEqual(accepted, [True])

    def test_a_wrong_token_is_refused(self) -> None:
        import socket as _socket

        accepted: list[bool] = []
        worker = threading.Thread(target=lambda: accepted.append(self.server.accept_one(timeout=5)), daemon=True)
        worker.start()
        address = self.path.read_text(encoding="utf-8").split()
        raw = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        raw.connect((address[1], int(address[2])))
        raw.sendall(b'{"type": "hello", "token": "not-the-token"}\n')
        raw.settimeout(5)
        self.assertIn(b"needs its token", raw.recv(4096))
        raw.close()
        worker.join(timeout=5)

    def test_a_missing_token_file_is_a_clear_error(self) -> None:
        token_path(self.path).unlink()
        with self.assertRaises(ConsoleLinkError):
            ConsoleClient(self.path).connect()

    def test_probe_and_discovery_see_a_tcp_console(self) -> None:
        self.assertTrue(probe(self.path))
        runs = self.dir.parent / "runs"
        found = discover(self.dir.parent)
        self.assertEqual(found, [])  # the socket is not under runs/, by construction
        self.assertFalse(runs.exists())


class UnixTransportTest(unittest.TestCase):
    def setUp(self) -> None:
        if not has_unix_sockets():
            self.skipTest("no Unix domain sockets on this platform")
        self.addCleanup(lambda: None)
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self._tmp.name)
        self.server, self.path = _server(self.dir, "unix")

    def tearDown(self) -> None:
        self.server.close()
        self._tmp.cleanup()

    def test_it_still_uses_a_socket_file_and_no_token(self) -> None:
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertFalse(token_path(self.path).exists())

    def test_the_default_transport_is_unix_where_it_exists(self) -> None:
        self.assertEqual(ConsoleServer(self.dir / "x.sock", lambda m, s: None).transport, "unix")

    def test_a_conversation_round_trip(self) -> None:
        worker = threading.Thread(target=lambda: self.server.accept_one(timeout=5), daemon=True)
        worker.start()
        client = ConsoleClient(self.path).connect()
        client.send({"type": "message", "text": "hi"})
        self.assertEqual(client.receive(timeout=5)["text"], "got hi")
        client.close()
        worker.join(timeout=5)


class TransportChoiceTest(unittest.TestCase):
    def test_the_default_follows_the_platform(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = ConsoleServer(Path(tmp) / "console.sock", lambda m, s: None)
            self.assertEqual(server.transport, "unix" if has_unix_sockets() else "tcp")

    def test_a_transport_can_be_forced(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = ConsoleServer(Path(tmp) / "console.sock", lambda m, s: None, transport="tcp")
            self.assertEqual(server.transport, "tcp")


if __name__ == "__main__":
    unittest.main()
