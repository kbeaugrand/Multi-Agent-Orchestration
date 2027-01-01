"""The protocol clients, driven through the real proxy against local TLS servers (#236).

The fixtures record every line they receive, so "a reader cannot change mail" is asserted on what
reached the server rather than on what the client meant to send.
"""

from __future__ import annotations

import contextlib
import dataclasses
import shutil
import socket
import socketserver
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from orchestra.netclients import Client, ImapClient, Result, SmtpClient, tunnel, vault_credential
from orchestra.protocols import DECLARED, IMAP, SMTP, Protocol, Protocols
from orchestra.webproxy import Proxy, parse_allowlist

PASSWORD = "app-password-for-the-test"  # noqa: S105 - a fixture
MESSAGE = b"Subject: hello\r\n\r\nbody of the message\r\n"


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, handler: type, context: ssl.SSLContext) -> None:
        self.context = context
        self.received: list[str] = []
        self.connections = 0
        self.offer_tls = True
        super().__init__(("127.0.0.1", 0), handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, request: Any, client_address: Any) -> None:
        return  # a client that hangs up is part of the tests


class _Lines(socketserver.BaseRequestHandler):
    def setup(self) -> None:
        self.server.connections += 1  # type: ignore[attr-defined]
        self.sock = self.request
        self.file = self.sock.makefile("rb")

    def send(self, text: str) -> None:
        self.sock.sendall(text.encode() + b"\r\n")

    def line(self) -> str:
        text = self.file.readline().decode("utf-8", "replace").rstrip("\r\n")
        if text:
            self.server.received.append(text)  # type: ignore[attr-defined]
        return text

    def upgrade(self) -> None:
        self.sock = self.server.context.wrap_socket(self.sock, server_side=True)  # type: ignore[attr-defined]
        self.file = self.sock.makefile("rb")


class _ImapHandler(_Lines):
    def handle(self) -> None:
        offer = self.server.offer_tls  # type: ignore[attr-defined]
        self.send("* OK ready")
        while line := self.line():
            tag, command, *rest = line.split(" ", 2)
            command = command.upper()
            if command == "CAPABILITY":
                self.send("* CAPABILITY IMAP4rev1" + (" STARTTLS" if offer else ""))
            elif command == "STARTTLS":
                self.send(f"{tag} OK go")
                self.upgrade()
                continue
            elif command == "LIST":
                self.send('* LIST () "/" INBOX')
            elif command == "EXAMINE":
                self.send("* 1 EXISTS")
            elif command == "SEARCH":
                if line.endswith("}"):
                    size = int(line.rsplit("{", 1)[1][:-1])
                    self.send("+ go")
                    self.server.received.append("literal:" + self.file.read(size).decode())  # type: ignore[attr-defined]
                    self.file.readline()
                self.send("* SEARCH 1")
            elif command == "FETCH" and "SIZE" in line:
                self.send(f"* 1 FETCH (RFC822.SIZE {len(MESSAGE)})")
            elif command == "FETCH":
                self.sock.sendall(b"* 1 FETCH (BODY[] {%d}\r\n%s)\r\n" % (len(MESSAGE), MESSAGE))
            elif command == "LOGOUT":
                self.send("* BYE")
            self.send(f"{tag} OK done")


class _SmtpHandler(_Lines):
    def handle(self) -> None:
        self.send("220 ready")
        while line := self.line():
            command = line.split(" ", 1)[0].upper()
            if command == "EHLO":
                offer = self.server.offer_tls  # type: ignore[attr-defined]
                self.send("250-localhost\r\n" + ("250-STARTTLS\r\n" if offer else "") + "250 AUTH PLAIN")
            elif command == "STARTTLS":
                self.send("220 go")
                self.upgrade()
            elif command == "AUTH":
                self.send("235 ok")
            elif command == "DATA":
                self.send("354 go")
                while self.line() != ".":
                    pass
                self.send("250 ok")
            elif command == "QUIT":
                self.send("221 bye")
                return
            else:
                self.send("250 ok")


@unittest.skipUnless(shutil.which("openssl"), "openssl makes the test certificate")
class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        key, cert = Path(cls._tmp.name) / "key.pem", Path(cls._tmp.name) / "cert.pem"
        subprocess.run(  # noqa: S603
            [str(shutil.which("openssl")), "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
             "-keyout", str(key), "-out", str(cert)],
            check=True, capture_output=True,
        )
        cls.server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.server_context.load_cert_chain(cert, key)
        cls.client_context = ssl.create_default_context(cafile=str(cert))

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def serve(self, handler: type) -> _Server:
        server = _Server(handler, self.server_context)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def make(self, cls: type[Client], declaration: Protocol, port: int, **options: Any) -> Client:
        """A client, its proxy and the records of both, for a declaration moved to a local port."""
        local = dataclasses.replace(declaration, ports=(port,), **options.pop("declare", {}))
        others = tuple(p for p in DECLARED if p.name != local.name)
        protocols = Protocols((*others, local), enabled=(local.name,))
        allowlist = options.pop("allowlist", f"{local.name}://localhost:{port}")
        self.records: list[dict[str, Any]] = []
        self.proxied: list[dict[str, Any]] = []
        proxy = Proxy(
            parse_allowlist(""), self.proxied.append,
            tunnels=lambda host, number: protocols.tunnel(host, number, allowlist=allowlist),
        ).start()
        self.addCleanup(proxy.stop)
        client = cls(
            "localhost", port, protocols=protocols, allowlist=allowlist,
            proxy=f"127.0.0.1:{proxy.address[1]}", context=self.client_context,
            credential=options.pop("credential", lambda: {"username": "me@example.com", "password": PASSWORD}),
            record=self.records.append, **options,
        )
        self.addCleanup(client.close)
        return client

    def assert_no_secret(self, *results: Result) -> None:
        self.assertNotIn(PASSWORD, str(self.records) + str(self.proxied) + str(results))


class ImapTest(_Base):
    def test_list_search_and_fetch_change_nothing(self) -> None:
        server = self.serve(_ImapHandler)
        client = self.make(ImapClient, IMAP, server.server_address[1])
        connected = client.connect()
        self.assertTrue(connected.ok, connected.reason)
        listed = client.run("list")
        found = client.run("search", {"text": "facture été"})
        fetched = client.run("fetch", {"id": "1"})
        self.assertTrue(listed.ok and found.ok and fetched.ok, (listed, found, fetched))
        self.assertEqual(found.data, ["1"])
        self.assertIn("body of the message", fetched.data)
        self.assertIn("literal:facture été", server.received)
        commands = {line.split(" ")[1].upper() for line in server.received if len(line.split(" ")) > 1}
        self.assertFalse(commands & {"SELECT", "STORE", "EXPUNGE", "APPEND", "COPY"}, commands)
        self.assertEqual(self.proxied[0]["protocol"], "imap")
        self.assertEqual(set(self.records[0]), {"protocol", "host", "port", "allowed", "reason"})
        self.assert_no_secret(connected, listed, found)

    def test_a_command_cannot_be_smuggled_in_an_argument(self) -> None:
        server = self.serve(_ImapHandler)
        client = self.make(ImapClient, IMAP, server.server_address[1])
        self.assertTrue(client.connect().ok)
        for operation, args in (
            ("search", {"text": "x\r\nz STORE 1 +FLAGS (\\Deleted)"}),
            ("search", {"folder": 'INBOX"\r\nz EXPUNGE', "text": "x"}),
            ("fetch", {"id": "1:*"}),
            ("store", {"id": "1"}),
        ):
            with self.subTest(operation=operation, args=args):
                self.assertFalse(client.run(operation, args).ok)
        self.assertNotIn("STORE", " ".join(server.received))
        self.assertNotIn("EXPUNGE", " ".join(server.received))

    def test_a_server_without_tls_never_sees_the_password(self) -> None:
        server = self.serve(_ImapHandler)
        server.offer_tls = False
        client = self.make(ImapClient, IMAP, server.server_address[1])
        result = client.connect()
        self.assertFalse(result.ok)
        self.assertIn("TLS", result.reason)
        self.assertNotIn(PASSWORD, " ".join(server.received))

    def test_a_refused_call_opens_no_connection(self) -> None:
        server = self.serve(_ImapHandler)
        client = self.make(ImapClient, IMAP, server.server_address[1], allowlist="localhost")
        self.assertFalse(client.connect().ok)
        self.assertEqual(server.connections, 0)
        self.assertFalse(self.records[0]["allowed"])

    def test_the_proxy_takes_its_own_decision(self) -> None:
        server = self.serve(_ImapHandler)
        port = server.server_address[1]
        self.make(ImapClient, IMAP, port, allowlist="localhost:1")
        proxy = Proxy(parse_allowlist(""), self.proxied.append).start()
        self.addCleanup(proxy.stop)
        with contextlib.suppress(socket.timeout), self.assertRaisesRegex(RuntimeError, "would not open"):
            tunnel(f"127.0.0.1:{proxy.address[1]}", "localhost", port)
        self.assertEqual(server.connections, 0)

    def test_the_size_and_rate_limits_hold(self) -> None:
        server = self.serve(_ImapHandler)
        limits = dataclasses.replace(IMAP.limits, max_bytes=10, rate_per_minute=2)
        client = self.make(ImapClient, IMAP, server.server_address[1], declare={"limits": limits})
        self.assertTrue(client.connect().ok)
        self.assertIn("byte limit", client.run("fetch", {"id": "1"}).reason)
        client.run("search")
        self.assertIn("in a minute", client.run("search").reason)


class CredentialTest(_Base):
    def test_the_credential_comes_from_the_vault_by_request_id(self) -> None:
        server = self.serve(_ImapHandler)
        asked: list[str] = []

        def read(request_id: str) -> dict[str, str]:
            asked.append(request_id)
            return {"username": "me@example.com", "password": PASSWORD, "extra": "not asked for"}

        client = self.make(
            ImapClient, IMAP, server.server_address[1],
            credential=vault_credential("req-42", IMAP.fields, read=read),
        )
        connected = client.connect()
        self.assertTrue(connected.ok, connected.reason)
        self.assertEqual(asked, ["req-42"])
        # Only the fields the declaration names are kept, and the value reaches no record.
        self.assert_no_secret(connected, client.run("list"))

    def test_a_field_the_credential_lacks_is_a_refusal_that_names_it(self) -> None:
        server = self.serve(_ImapHandler)
        client = self.make(
            ImapClient, IMAP, server.server_address[1],
            credential=vault_credential("req-43", IMAP.fields, read=lambda rid: {"username": "me@example.com"}),
        )
        result = client.connect()
        self.assertFalse(result.ok)
        self.assertIn("password", result.reason)
        self.assertEqual(server.connections, 0)  # refused before anything was dialled
        self.assertNotIn("me@example.com", str(self.records))

    def test_a_vault_that_cannot_be_read_does_not_leak_its_error(self) -> None:
        server = self.serve(_ImapHandler)

        def broken(request_id: str) -> dict[str, str]:
            raise RuntimeError(f"vault sealed: {PASSWORD}")

        client = self.make(
            ImapClient, IMAP, server.server_address[1],
            credential=vault_credential("req-44", IMAP.fields, read=broken),
        )
        result = client.connect()
        self.assertFalse(result.ok)
        self.assertIn("RuntimeError", result.reason)
        self.assert_no_secret(result)
        self.assertEqual(server.connections, 0)

    def test_the_declaration_says_which_fields_a_protocol_needs(self) -> None:
        self.assertEqual(IMAP.fields, ("username", "password"))
        self.assertEqual(SMTP.fields, ("username", "password"))


class SmtpTest(_Base):
    def test_send_reaches_a_named_recipient_and_no_other(self) -> None:
        server = self.serve(_SmtpHandler)
        client = self.make(SmtpClient, SMTP, server.server_address[1], recipients=("you@example.com",))
        connected = client.connect()
        self.assertTrue(connected.ok, connected.reason)
        other = client.run("send", {"to": ["you@example.com", "them@example.com"], "body": "hi"})
        self.assertFalse(other.ok)
        self.assertFalse([line for line in server.received if line.lower().startswith("rcpt")])
        sent = client.run("send", {"to": "you@example.com", "subject": "s", "body": "hi"})
        self.assertTrue(sent.ok, sent.reason)
        self.assertEqual(len([line for line in server.received if line.lower().startswith("rcpt")]), 1)
        injected = client.run("send", {"to": "you@example.com", "subject": "s\r\nBcc: them@example.com"})
        self.assertFalse(injected.ok)
        self.assert_no_secret(connected, sent, other)

    def test_a_server_without_tls_is_refused(self) -> None:
        server = self.serve(_SmtpHandler)
        server.offer_tls = False
        client = self.make(SmtpClient, SMTP, server.server_address[1])
        self.assertIn("TLS", client.connect().reason)
        self.assertFalse([line for line in server.received if line.startswith("AUTH")])


class _EchoHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        while data := self.request.recv(100):
            self.request.sendall(data)


class _EchoClient(Client):
    name = "echo"

    def _login(self) -> None:
        self.sock = tunnel(self.proxy, self.host, self.port)

    def _op_ping(self, args: dict[str, Any]) -> tuple[str, int]:
        self.sock.sendall(b"ping")
        return self.sock.recv(4).decode(), 4

    def close(self) -> None:
        super().close()
        if hasattr(self, "sock"):
            self.sock.close()


class ThirdProtocolTest(_Base):
    def test_a_declaration_and_a_client_are_enough(self) -> None:
        server = self.serve(_EchoHandler)
        port = server.server_address[1]
        echo = Protocol(name="echo", ports=(port,), tls="none", operations=("ping",))
        protocols = Protocols.from_env({}).with_protocol(echo)
        allowlist = f"echo://localhost:{port}"
        proxy = Proxy(
            parse_allowlist(""), lambda step: None,
            tunnels=lambda host, number: protocols.tunnel(host, number, allowlist=allowlist),
        ).start()
        self.addCleanup(proxy.stop)
        client = _EchoClient(
            "localhost", protocols=protocols, allowlist=allowlist,
            proxy=f"127.0.0.1:{proxy.address[1]}", credential=dict, record=lambda step: None,
        )
        self.addCleanup(client.close)
        self.assertTrue(client.connect().ok)
        self.assertEqual(client.run("ping").data, "ping")


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
