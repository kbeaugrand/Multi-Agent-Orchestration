"""The clients of the declared protocols: one shape, a closed set of operations (#236).

Every client is ``connect``, ``run(operation, args)``, ``close``, and answers with a
:class:`Result`. It reaches its server through the proxy and no other way, asks
:meth:`orchestra.protocols.Protocols.decide` before it opens anything, records the attempt, and
resolves the credential at the moment of the login, without keeping it.

There is no operation that sends what the caller wrote as a protocol command. IMAP arguments are
checked or sent as literals, because a line break in a search term would otherwise be a second
command - and that command could be a STORE.
"""

from __future__ import annotations

import contextlib
import imaplib
import re
import smtplib
import socket
import ssl
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any

from .protocols import Protocol, Protocols

TIMEOUT_S = 20.0
#: An IMAP message number, and nothing that could be a set or a command.
NUMBER = re.compile(r"^[0-9]{1,10}$")
#: A folder name that needs no escaping inside quotes.
FOLDER = re.compile(r"^[^\x00-\x1f\x7f\"\\*%]{1,200}$")

Credential = Callable[[], Mapping[str, str]]
Record = Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class Result:
    """What every operation of every protocol answers with."""

    ok: bool
    data: Any = None
    bytes: int = 0
    reason: str = ""


class Refused(RuntimeError):
    """An operation this client will not perform, and why."""


def tunnel(proxy: str, host: str, port: int, timeout_s: float = TIMEOUT_S) -> socket.socket:
    """A CONNECT tunnel through the proxy, which takes its own decision on it."""
    proxy_host, _, proxy_port = proxy.rpartition("//")[2].rstrip("/").rpartition(":")
    if not proxy_host or not proxy_port.isdigit():
        raise Refused("no proxy is configured (ORCH_WEB_PROXY), so there is no route to use")
    sock = socket.create_connection((proxy_host, int(proxy_port)), timeout=timeout_s)
    try:
        sock.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode("ascii"))
        # One byte at a time: the server's greeting may follow the blank line at once.
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            byte = sock.recv(1)
            if not byte or len(head) > 8_000:
                raise Refused("the proxy closed the connection")
            head += byte
        status = head.split(b"\r\n", 1)[0].split()
        if len(status) < 2 or status[1] != b"200":
            raise Refused(f"the proxy would not open a tunnel to {host}:{port}")
    except BaseException:
        sock.close()
        raise
    return sock


class Client:
    """What is the same for every protocol: the decision, the record, and the limits."""

    name = ""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        protocols: Protocols,
        allowlist: str,
        proxy: str,
        credential: Credential,
        record: Record,
        context: ssl.SSLContext | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.host = host
        self.protocols = protocols
        self.allowlist = allowlist
        self.proxy = proxy
        self._credential = credential
        self._record = record
        self.context = context or ssl.create_default_context()
        self._clock = clock
        declared = protocols.get(self.name)
        self.declaration: Protocol = declared or Protocol(name=self.name, ports=())
        self.port = port if port is not None else (self.declaration.port() or 0)
        self._open = False
        self._started = 0.0
        self._times: list[float] = []
        self._count = 0
        self._bytes = 0

    def _note(self, allowed: bool, reason: str) -> None:
        self._record({"protocol": self.name, "host": self.host, "port": self.port,
                      "allowed": allowed, "reason": reason})

    def connect(self) -> Result:
        decision = self.protocols.decide(self.name, self.host, self.port, allowlist=self.allowlist)
        if not decision.allowed:
            self._note(False, decision.reason)
            return Result(False, reason=f"{decision.reason} (fix: {decision.fix})")
        try:
            self._login()
        except Refused as exc:
            return self._failed(str(exc))
        except (imaplib.IMAP4.error, smtplib.SMTPException):
            # The server's words are not passed on: some echo what they were sent.
            return self._failed("the server refused the session or the login; it was not retried")
        except (OSError, ssl.SSLError, ValueError) as exc:
            # The type alone: an encoding error would quote the string it choked on.
            return self._failed(f"the connection failed: {type(exc).__name__}")
        self._open = True
        self._started = self._clock()
        self._note(True, decision.reason)
        return Result(True)

    def _failed(self, reason: str) -> Result:
        self.close()
        self._note(False, reason)
        return Result(False, reason=reason)

    def run(self, operation: str, args: Mapping[str, Any] | None = None) -> Result:
        try:
            if not self.declaration.allows(operation):
                raise Refused(f"{self.name} has no operation {operation!r}")
            if not self._open:
                raise Refused("there is no open session")
            self._spend()
            data, size = getattr(self, f"_op_{operation}")(dict(args or {}))
        except Refused as exc:
            self._note(False, str(exc))
            return Result(False, reason=str(exc))
        except (imaplib.IMAP4.error, smtplib.SMTPException, OSError, ValueError) as exc:
            reason = f"{operation} failed: {type(exc).__name__}"
            self._note(False, reason)
            return Result(False, reason=reason)
        self._note(True, operation)
        return Result(True, data=data, bytes=size)

    def _spend(self) -> None:
        limits, now = self.declaration.limits, self._clock()
        if now - self._started > limits.session_s:
            raise Refused(f"the session is older than {limits.session_s}s")
        if self._count >= limits.max_operations:
            raise Refused(f"the session reached {limits.max_operations} operations")
        self._times = [moment for moment in self._times if now - moment < 60]
        if len(self._times) >= limits.rate_per_minute:
            raise Refused(f"more than {limits.rate_per_minute} operations in a minute")
        self._times.append(now)
        self._count += 1

    def _take(self, size: int) -> None:
        if self._bytes + size > self.declaration.limits.max_bytes:
            raise Refused(f"this would pass the {self.declaration.limits.max_bytes} byte limit")
        self._bytes += size

    def _secret(self) -> tuple[str, str]:
        """The login, read at the moment of use and kept for the length of one login.

        The declaration says which fields it needs, so a protocol that needs a token rather than
        a password asks for a token, and the client does not guess (#236).
        """
        values = self._credential()
        wanted = self.declaration.fields or ("username", "password")
        missing = [name for name in wanted if not str(values.get(name, "")).strip()]
        if missing:
            raise Refused(
                "the credential holds no "
                + ", ".join(missing)
                + ": ask for it through the vault page, then try again"
            )
        if "username" not in wanted or "password" not in wanted:
            raise Refused(f"{self.name} needs a login this client cannot send")
        return str(values["username"]), str(values["password"])

    def _login(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        self._open = False


class _Imap(imaplib.IMAP4):
    """imaplib over the tunnel; TLS from the first byte when the port asks for it."""

    def __init__(self, dial: Callable[[], socket.socket], host: str, port: int) -> None:
        self._dial = dial
        super().__init__(host, port)

    def _create_socket(self, timeout: float | None = None) -> socket.socket:
        return self._dial()


class ImapClient(Client):
    """A reader. Folders are opened read-only and bodies are peeked, so nothing changes."""

    name = "imap"
    _session: _Imap | None = None

    def _dial(self) -> socket.socket:
        sock = tunnel(self.proxy, self.host, self.port)
        if self.port in self.declaration.tls_ports:
            return self.context.wrap_socket(sock, server_hostname=self.host)
        return sock

    def _login(self) -> None:
        # The credential first: a missing field is a refusal that costs no connection.
        username, password = self._secret()
        session = self._session = _Imap(self._dial, self.host, self.port)
        if self.port not in self.declaration.tls_ports and self.declaration.tls != "none":
            if "STARTTLS" not in session.capabilities:
                raise Refused("the server will not speak TLS, and imap requires it")
            session.starttls(self.context)
        session.login(username, password)

    def _select(self, args: Mapping[str, Any]) -> _Imap:
        session = self._session
        if session is None:
            raise Refused("there is no open session")
        folder = str(args.get("folder") or "INBOX")
        if not FOLDER.match(folder) or not folder.isascii():
            raise Refused("that is not a folder name")
        if session.select(f'"{folder}"', readonly=True)[0] != "OK":
            raise Refused("the folder could not be opened")
        return session

    def _op_list(self, args: dict[str, Any]) -> tuple[list[str], int]:
        if self._session is None:
            raise Refused("there is no open session")
        status, lines = self._session.list()
        if status != "OK":
            raise Refused("the folders could not be listed")
        names = [line.decode("utf-8", "replace") for line in lines if isinstance(line, bytes)]
        size = sum(len(name) for name in names)
        self._take(size)
        return names, size

    def _op_search(self, args: dict[str, Any]) -> tuple[list[str], int]:
        text = str(args.get("text") or "")
        if len(text) > 500 or any(ord(char) < 32 for char in text):
            raise Refused("a search term is one line of at most 500 characters")
        session = self._select(args)
        if text:
            # A literal is counted bytes, so nothing in it is read as a command.
            session.literal = text.encode("utf-8")  # type: ignore[assignment]
            status, found = session.search("CHARSET", "UTF-8", "TEXT")
        else:
            status, found = session.search(None, "ALL")
        if status != "OK":
            raise Refused("the search failed")
        numbers = (found[0] or b"").decode("ascii", "replace").split()
        size = sum(len(number) for number in numbers)
        self._take(size)
        return numbers, size

    def _op_fetch(self, args: dict[str, Any]) -> tuple[str, int]:
        number = str(args.get("id") or "")
        if not NUMBER.match(number):
            raise Refused("fetch takes one message number")
        session = self._select(args)
        status, sized = session.fetch(number, "(RFC822.SIZE)")
        found = re.search(rb"RFC822\.SIZE (\d+)", b" ".join(x for x in sized if isinstance(x, bytes)))
        if status != "OK" or not found:
            raise Refused("there is no such message")
        self._take(int(found.group(1)))
        status, parts = session.fetch(number, "(BODY.PEEK[])")
        raw = next((part[1] for part in parts if isinstance(part, tuple)), None)
        if status != "OK" or raw is None:
            raise Refused("the message could not be read")
        return raw.decode("utf-8", "replace"), len(raw)

    def close(self) -> None:
        super().close()
        session, self._session = self._session, None
        if session is not None:
            with contextlib.suppress(imaplib.IMAP4.error, OSError):
                session.logout()


class _Smtp(smtplib.SMTP):
    def __init__(self, dial: Callable[[], socket.socket]) -> None:
        self._dial = dial
        super().__init__(timeout=TIMEOUT_S)

    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        return self._dial()


class SmtpClient(Client):
    """A sender, to the recipients the contract names and nobody else."""

    name = "smtp"
    _session: _Smtp | None = None

    def __init__(self, host: str, port: int | None = None, *, recipients: Sequence[str] = (),
                 **options: Any) -> None:
        super().__init__(host, port, **options)
        self.recipients = frozenset(address.strip().lower() for address in recipients)
        self._sender = ""

    def _dial(self) -> socket.socket:
        sock = tunnel(self.proxy, self.host, self.port)
        if self.port in self.declaration.tls_ports:
            return self.context.wrap_socket(sock, server_hostname=self.host)
        return sock

    def _login(self) -> None:
        username, password = self._secret()  # before dialling, as for imap
        session = self._session = _Smtp(self._dial)
        session._host = self.host  # type: ignore[attr-defined]  # STARTTLS checks the certificate against it
        code, _ = session.connect(self.host, self.port)
        if code != 220:
            raise Refused("the server did not greet")
        session.ehlo()
        if self.port not in self.declaration.tls_ports and self.declaration.tls != "none":
            if not session.has_extn("starttls"):
                raise Refused("the server will not speak TLS, and smtp requires it")
            session.starttls(context=self.context)
            session.ehlo()
        session.login(username, password)
        self._sender = username

    def _op_send(self, args: dict[str, Any]) -> tuple[list[str], int]:
        raw = args.get("to") or []
        to = [str(address).strip() for address in ([raw] if isinstance(raw, str) else raw)]
        if not to:
            raise Refused("send needs at least one recipient")
        unnamed = [address for address in to if address.lower() not in self.recipients]
        if unnamed:
            raise Refused(f"the contract does not name {', '.join(unnamed)!r} as a recipient")
        message = EmailMessage()
        message["From"] = self._sender
        message["To"] = ", ".join(to)
        message["Subject"] = str(args.get("subject") or "")
        message.set_content(str(args.get("body") or ""))
        size = len(message.as_bytes())
        self._take(size)
        if self._session is None:
            raise Refused("there is no open session")
        refused = self._session.send_message(message, from_addr=self._sender, to_addrs=to)
        if refused:
            raise Refused(f"the server refused {', '.join(refused)}")
        return to, size

    def close(self) -> None:
        super().close()
        session, self._session = self._session, None
        if session is not None:
            with contextlib.suppress(smtplib.SMTPException, OSError):
                session.quit()


CLIENTS: dict[str, type[Client]] = {ImapClient.name: ImapClient, SmtpClient.name: SmtpClient}


def vault_credential(
    request_id: str,
    fields: tuple[str, ...],
    read: Callable[[str], Mapping[str, str]] | None = None,
) -> Credential:
    """A credential read from the vault by request id, at the moment of use (#236).

    The person saved it through the page that writes the vault (#229); the request id is what
    names it, and the declaration says which fields it holds. The value is read inside
    ``_secret``, handed to the login, and never stored on the client, in a record, a reason, a
    log or a prompt. A missing field is a refusal with the field's name - never a retry, and
    never a fallback to something emptier.
    """

    def load() -> Mapping[str, str]:
        source = read or _vault_values
        try:
            stored = source(request_id)
        except Exception as exc:  # noqa: BLE001 - the vault's own errors are not ours to leak
            raise Refused(f"the saved credential could not be read: {type(exc).__name__}") from None
        missing = [name for name in fields if not str(stored.get(name, "")).strip()]
        if missing:
            raise Refused(
                "the saved credential has no " + ", ".join(missing)
                + ": ask for it again through the vault page"
            )
        return {name: str(stored[name]) for name in fields}

    return load


def _vault_values(request_id: str) -> Mapping[str, str]:
    """What the page wrote for this request, in memory, from the vault."""
    from .credential_flow import values

    return values(request_id)
