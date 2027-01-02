"""A two-way line between a person and a running orchestrator.

The transport is a Unix socket inside the run directory, mode 0600, owned by the
orchestrator's uid. No TCP port, no network: a container that runs agent code mounts
only its own unit directory, so it has no path to this socket, and the socket refuses
a peer whose uid is not the orchestrator's even if it somehow reaches it.

Messages are one JSON object per line, in both directions:

  person -> orchestrator  {"type": "message"|"answer"|"approve"|"deny", ...}
  orchestrator -> person  {"type": "say"|"ask"|"progress"|"validate"|"done", ...}

One client at a time: a second attach is refused with a reason rather than silently
sharing the stream, because two people answering the same question is worse than one
being told to wait.

Two transports, because Windows has no Unix domain socket that survives a Docker bind
mount and no peer credentials at all:

- ``unix``: a socket file, mode 0600, and the peer's uid is checked against ours
  (``SO_PEERCRED`` on Linux, ``getpeereid`` on macOS). This is the default on POSIX.
- ``tcp``: a loopback port, and a random token in ``console.token`` (mode 0600) that
  the client must present in its first line. Used when a Unix socket is unavailable,
  which is the Windows case. The token is weaker than a kernel-verified peer uid - it
  is a secret in a file only the user can read - and ``docs/security-model.md`` says so
  in those words.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import secrets
import socket
import struct
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MODE = 0o600
TOKEN_BYTES = 32
HELLO = "hello"
#: What a person can send. `attachment` is a file they shared: the console stores it and
#: tells the run, which fetches it into its inputs (#372).
PERSON_TYPES = {"message", "answer", "approve", "deny", "attachment"}
ORCHESTRATOR_TYPES = {"say", "ask", "progress", "validate", "done", "history", "token", "status"}


class ConsoleLinkError(RuntimeError):
    """Raised when the link cannot be opened, or a message is not acceptable."""


def encode(message: dict[str, Any]) -> bytes:
    if not isinstance(message.get("type"), str):
        raise ConsoleLinkError("every message needs a type")
    return (json.dumps(message, sort_keys=True) + "\n").encode("utf-8")


def decode(line: bytes, allowed: set[str]) -> dict[str, Any]:
    try:
        message = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ConsoleLinkError(f"not a JSON line: {exc}") from exc
    if not isinstance(message, dict) or not isinstance(message.get("type"), str):
        raise ConsoleLinkError("every message needs a type")
    if message["type"] not in allowed:
        raise ConsoleLinkError(f"unexpected message type: {message['type']}")
    return message


def peer_uid(connection: socket.socket) -> int | None:
    """The uid on the other end, when the platform can tell us. None means unknown."""
    try:
        if hasattr(socket, "SO_PEERCRED"):  # Linux
            raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", raw)
            return int(uid)
        if hasattr(connection, "getpeereid"):  # macOS and the BSDs
            uid, _gid = connection.getpeereid()
            return int(uid)
    except OSError:
        return None
    return None


class Transcript:
    """The conversation, on disk, so a person who attaches later still sees it.

    One JSON object per line, both directions, next to the socket (``console.log`` in the
    run directory). Append-only and never required: a transcript that cannot be written
    or read must not stop a run or a conversation, so every failure here is swallowed and
    the console keeps working without it.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def append(self, direction: str, message: dict[str, Any]) -> None:
        record = {"at": time.time(), "from": direction, "message": message}
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            return

    def entries(self) -> list[dict[str, Any]]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        found: list[dict[str, Any]] = []
        for line in lines:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue  # a half-written last line from a killed run is not an error
            if isinstance(record, dict) and isinstance(record.get("message"), dict):
                found.append(record)
        return found


@dataclass
class Session:
    """What the orchestrator side sees: who is attached, and how to talk back."""

    connection: socket.socket
    _lock: threading.Lock
    #: Where the conversation is written, when the server has a transcript.
    transcript: Transcript | None = None

    def send(self, message: dict[str, Any]) -> None:
        if message.get("type") not in ORCHESTRATOR_TYPES:
            raise ConsoleLinkError(f"the orchestrator cannot send {message.get('type')!r}")
        # A streamed piece is a display, not a turn: a transcript of it would be thousands of
        # half-words in the conversation, and the finished `say` already carries the text.
        if self.transcript is not None and message.get("type") not in {"history", "token", "status"}:
            self.transcript.append("orchestrator", message)
        with self._lock:
            try:
                self.connection.sendall(encode(message))
            except OSError as exc:
                raise ConsoleLinkError(f"the person detached: {exc}") from exc

    def say(self, text: str) -> None:
        self.send({"type": "say", "text": text})

    def status(self, text: str, *, step: str = "") -> None:
        """Where the run is, in words (#259): a line to read, not a turn of the conversation."""
        self.send({"type": "status", "text": text, "step": step})

    def token(self, text: str, *, phase: str = "") -> None:
        """One piece of an answer as it is written (#259): printed, never stored as a turn."""
        self.send({"type": "token", "text": text, "phase": phase})

    def progress(self, unit: str, state: str, **extra: Any) -> None:
        self.send({"type": "progress", "unit": unit, "state": state, **extra})

    def ask(self, question_id: str, text: str, choices: list[str] | None = None) -> None:
        self.send({"type": "ask", "id": question_id, "text": text, "choices": choices or []})

    def validate(self, request_id: str, what: str, details: dict[str, Any]) -> None:
        self.send({"type": "validate", "id": request_id, "what": what, "details": details})


class Responder:
    """Where an answer lands: the reader thread delivers, the lead waits.

    A question and its answer share an id. Without this, the lead would have to poll
    the socket while it works, which is the same as not having a console.
    """

    def __init__(self) -> None:
        self._waiters: dict[str, queue.Queue[dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def expect(self, request_id: str) -> None:
        with self._lock:
            self._waiters[request_id] = queue.Queue()

    def forget(self, request_id: str) -> None:
        with self._lock:
            self._waiters.pop(request_id, None)

    def deliver(self, message: dict[str, Any]) -> bool:
        request_id = str(message.get("id", ""))
        with self._lock:
            waiter = self._waiters.get(request_id)
        if waiter is None:
            return False
        waiter.put(message)
        return True

    def wait(self, request_id: str, timeout: float | None) -> dict[str, Any] | None:
        with self._lock:
            waiter = self._waiters.get(request_id)
        if waiter is None:
            return None
        try:
            return waiter.get(timeout=timeout)
        except queue.Empty:
            return None


def has_unix_sockets() -> bool:
    """Whether this platform can create a Unix domain socket at all."""
    return hasattr(socket, "AF_UNIX")


def token_path(socket_path: Path) -> Path:
    """The token sits next to the socket, with the same 0600 rule."""
    return Path(socket_path).with_name("console.token")


def new_token() -> str:
    return secrets.token_hex(TOKEN_BYTES)


def write_private(path: Path, value: str) -> None:
    """Write a secret, and make it unreadable to anyone else before it has content."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, MODE)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(value)


def read_token(socket_path: Path) -> str | None:
    path = token_path(socket_path)
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


class ConsoleServer:
    """Own the socket, accept one person, hand each message to a handler."""

    def __init__(
        self,
        path: Path,
        handler: Callable[[dict[str, Any], Session], None],
        *,
        expect_uid: int | None = None,
        transport: str | None = None,
    ) -> None:
        self.path = Path(path)
        #: "unix" when the platform has it, "tcp" otherwise. Decided at open time.
        self.transport = transport or ("unix" if has_unix_sockets() else "tcp")
        self.token: str | None = None
        self.handler = handler
        #: The conversation on disk, replayed to whoever attaches next.
        self.transcript = Transcript(self.path.parent / "console.log")
        # Windows has no os.getuid: there is no uid to expect, and the token is
        # what stands in for it.
        self.expect_uid = (os.getuid() if hasattr(os, "getuid") else None) if expect_uid is None else expect_uid
        self._socket: socket.socket | None = None
        self._attached = False
        self._lock = threading.Lock()
        #: The person currently attached, or None. The lead talks through this.
        self.session: Session | None = None

    def open(self) -> ConsoleServer:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            self.path.unlink()
        if self.transport == "tcp":
            # Windows: no Unix socket that survives a bind mount, and no peer uid. The
            # port is ephemeral and loopback-only; the token is the credential.
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            self._socket = server
            self.token = new_token()
            write_private(token_path(self.path), self.token)
            # The socket file is the address book entry: what to connect to, and how.
            write_private(
                self.path,
                f"tcp 127.0.0.1 {server.getsockname()[1]}",
            )
            return self
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self.path))
        os.chmod(self.path, MODE)
        server.listen(1)
        self._socket = server
        return self

    @property
    def mode(self) -> int:
        return self.path.stat().st_mode & 0o777

    def close(self) -> None:
        if self._socket is not None:
            self._socket.close()
            self._socket = None
        for path in (self.path, token_path(self.path)):
            # A fast reply can finish while the Windows client is still reading these files.
            for attempt in range(3):
                try:
                    path.unlink(missing_ok=True)
                    break
                except PermissionError as exc:
                    if getattr(exc, "winerror", None) != 32 or attempt == 2:
                        raise
                    time.sleep(0.02)

    def serve_forever(self) -> None:  # pragma: no cover - the loop is exercised in tests
        while self._socket is not None:
            self.accept_one()

    def notify(self, message: dict[str, Any]) -> bool:
        """Send to the person if one is attached. No one attached is not an error."""
        session = self.session
        if session is None:
            return False
        try:
            session.send(message)
        except ConsoleLinkError:
            return False
        return True

    def accept_one(self, timeout: float | None = None) -> bool:
        """Accept one person and read until they detach. Returns whether one attached."""
        if self._socket is None:
            raise ConsoleLinkError("the console socket is not open")
        self._socket.settimeout(timeout)
        try:
            connection, _ = self._socket.accept()
        except (TimeoutError, OSError):
            return False
        # Peer credentials only mean something on a Unix socket; on TCP the kernel
        # answers about the local process, which would compare us with ourselves.
        uid = peer_uid(connection) if self.transport == "unix" else None
        # Root is allowed as well as this process's own uid. The lead runs in its own
        # container as the agent uid (#166), and the supervisor - which started it and holds
        # the workspace - is root; the socket's 0600 mode is what keeps everyone else out,
        # and root can open it whatever this check says.
        def refuse(text: str) -> bool:
            """Tell the caller why, and close - without letting their timing kill the console.

            A caller that closes before reading (a liveness probe does exactly that) makes
            `sendall` raise, and an exception here ended `serve_forever`: one probe could take
            down a run's console link. The refusal is marked, so a caller that does read can
            tell "not taken" from "taken, no answer yet".
            """
            with contextlib.suppress(OSError):
                connection.sendall(encode({"type": "say", "text": text, "refused": True}))
            connection.close()
            return False

        if (
            uid is not None
            and self.expect_uid is not None
            and uid not in {self.expect_uid, 0}
        ):
            return refuse("this console is not for your uid")
        with self._lock:
            if self._attached:
                return refuse("someone is already attached")
            self._attached = True
        session = Session(connection, threading.Lock(), self.transcript)
        self.session = session
        # Replay first, as one message: a person who detaches and comes back should see
        # what was said while they were away, and a replayed question must not look like
        # a live one waiting for an answer.
        history = self.transcript.entries()
        if history:
            with contextlib.suppress(ConsoleLinkError):
                session.send({"type": "history", "entries": history})
        # Read in a thread: the accept loop has to stay free, or a second person would
        # hang on a queued connection instead of being told to wait. The thread owns the
        # connection from here and closes it when the person detaches.
        threading.Thread(target=self._read, args=(connection, session), daemon=True).start()
        return True

    def _token_is_valid(self, line: bytes) -> bool:
        """The first line over TCP must carry the token from the 0600 file."""
        try:
            message = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        return message.get("type") == HELLO and message.get("token") == self.token

    def _read(self, connection: socket.socket, session: Session) -> None:
        try:
            first = True
            for line in _lines(connection):
                if first and self.transport == "tcp":
                    first = False
                    if not self._token_is_valid(line):
                        session.say("this console needs its token")
                        return
                    continue
                first = False
                try:
                    message = decode(line, PERSON_TYPES)
                    self.transcript.append("person", message)
                    self.handler(message, session)
                except ConsoleLinkError as exc:
                    session.say(f"ignored: {exc}")
        finally:
            # Half-close before closing: on Windows a hard close can reset the
            # connection before the peer has read the last line (WinError 10054).
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_WR)
            connection.close()
            with self._lock:
                self._attached = False
                self.session = None


def _lines(connection: socket.socket) -> Iterator[bytes]:
    buffer = b""
    while True:
        try:
            chunk = connection.recv(65536)
        except (ConnectionResetError, ConnectionAbortedError):
            # The person closed the terminal: a detach, not an error. Windows reports the
            # same detach as ConnectionAbortedError (WinError 10053) where POSIX reports
            # ConnectionResetError, and an uncaught one prints a traceback from the reader
            # thread for something that is only someone leaving.
            return
        if not chunk:
            return
        buffer += chunk
        while b"\n" in buffer:
            line, _, buffer = buffer.partition(b"\n")
            if line.strip():
                yield line


def render(message: dict[str, Any]) -> str:
    """One line a person can read, whatever the orchestrator sent."""
    kind = message.get("type")
    if kind == "history":
        # What was said before this attach, oldest first. A replayed question is shown as
        # history, never as a question waiting for an answer.
        lines: list[str] = []
        for entry in message.get("entries") or []:
            inner = entry.get("message") if isinstance(entry, dict) else None
            if not isinstance(inner, dict):
                continue
            if entry.get("from") == "person":
                text = str(inner.get("text") or "").strip()
                if text:
                    lines.append(f"you: {text}")
            else:
                rendered = render(inner)
                if rendered:
                    lines.append(rendered)
        if not lines:
            return ""
        return "--- earlier in this session ---\n" + "\n".join(lines)
    if kind == "say":
        return str(message.get("text", ""))
    if kind == "status":
        return f"· {message.get('text', '')}"
    if kind == "token":
        # The caller prints this one without a newline: a rendered line would break the flow.
        return ""
    if kind == "progress":
        unit = message.get("unit", "")
        state = message.get("state", "")
        extra = ", ".join(f"{key}={value}" for key, value in message.items() if key not in {"type", "unit", "state"})
        return f"[{unit}] {state}" + (f" ({extra})" if extra else "")
    if kind == "ask":
        choices = message.get("choices") or []
        suffix = f" ({' / '.join(choices)})" if choices else ""
        return f"? {message.get('text', '')}{suffix}"
    if kind == "validate":
        details = message.get("details") or {}
        shown = ", ".join(f"{key}={value}" for key, value in details.items())
        return f"! approve {message.get('what', 'this')}: {shown}"
    if kind == "done":
        return f"done: {message.get('status', '')} {message.get('run', '')}".strip()
    return str(message)


def reply_for(message: dict[str, Any], answer: str) -> dict[str, Any] | None:
    """Turn what the person typed into the message the orchestrator expects.

    Only a question or a validation needs an answer; anything else is free text.
    """
    kind = message.get("type")
    text = answer.strip()
    if kind == "ask":
        if not text:
            return None
        return {"type": "answer", "id": message.get("id", ""), "text": text}
    if kind == "validate":
        lowered = text.lower()
        if lowered in {"y", "yes", "o", "oui"}:
            return {"type": "approve", "id": message.get("id", "")}
        if lowered in {"n", "no", "non"}:
            return {"type": "deny", "id": message.get("id", "")}
        return None
    if not text:
        return None
    return {"type": "message", "text": text}


@dataclass(frozen=True)
class Discovered:
    """A console socket found on disk, and whether anything answers on it."""

    run_id: str
    path: Path
    modified: float
    live: bool


def probe(path: Path, timeout: float = 0.5) -> bool:
    """True when something is listening on this socket right now.

    A socket file outlives the process that created it, so its presence proves
    nothing: connecting is the only honest test. The probe connects and closes
    immediately, which the server treats as a person who changed their mind.
    """
    if not path.exists():
        return False
    try:
        address = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        address = ""
    if address.startswith("tcp "):
        _, host, port = address.split()
        client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        client.settimeout(timeout)
        try:
            client.connect((host, int(port)))
            return True
        except (OSError, ValueError):
            return False
        finally:
            client.close()
    if not hasattr(socket, "AF_UNIX"):
        # No Unix sockets on this platform: a file left behind by a run whose workspace
        # was copied here is a leftover, never something listening.
        return False
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    try:
        client.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        client.close()


def discover(workspace: Path, *, probe_liveness: bool = True) -> list[Discovered]:
    """Every ``runs/<id>/console.sock`` under the workspace, newest first.

    Newest first is the order a person expects - the session they just started - and
    ``live`` is what makes it safe to act on: a stale file is skipped, not chosen.
    """
    runs = Path(workspace) / "runs"
    found: list[Discovered] = []
    if not runs.is_dir():
        return found
    for path in runs.glob("*/console.sock"):
        try:
            modified = path.stat().st_mtime
        except OSError:
            continue
        # `probe` connects, and the console has one seat: a discovery pass that takes it
        # is how the session ended up refusing its own client. Callers that go on to
        # attach pass `probe_liveness=False` and let the real connection decide.
        found.append(Discovered(path.parent.name, path, modified, probe(path) if probe_liveness else False))
    found.sort(key=lambda item: item.modified, reverse=True)
    return found


class ConsoleClient:
    """The person's side: send, and read what the orchestrator says."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._socket: socket.socket | None = None
        self._buffer = b""

    def connect(self) -> ConsoleClient:
        if not self.path.exists():
            raise ConsoleLinkError(f"no orchestrator listening on {self.path}")
        address = self.path.read_text(encoding="utf-8").strip() if self._is_tcp() else ""
        if address.startswith("tcp "):
            _, host, port = address.split()
            token = read_token(self.path)
            if token is None:
                raise ConsoleLinkError(f"no token next to {self.path}")
            client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                client.connect((host, int(port)))
            except OSError as exc:
                raise ConsoleLinkError(f"cannot attach: {exc}") from exc
            self._socket = client
            self.send_hello(token)
            return self
        if not hasattr(socket, "AF_UNIX"):
            # A Unix-socket console on a platform without Unix sockets: a caller looking
            # for a live console must hear "cannot attach", not an AttributeError.
            raise ConsoleLinkError(f"{self.path} is a Unix socket, which this platform has no way to reach")
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.connect(str(self.path))
        except OSError as exc:
            client.close()  # a failed attach must not leave the socket open
            raise ConsoleLinkError(f"cannot attach: {exc}") from exc
        self._socket = client
        return self

    def _is_tcp(self) -> bool:
        """A TCP run writes its address into the socket path; a Unix one cannot."""
        try:
            return self.path.read_text(encoding="utf-8").startswith("tcp ")
        except (OSError, UnicodeDecodeError):
            return False

    def send_hello(self, token: str) -> None:
        """First line on a TCP console: the token from the 0600 file."""
        if self._socket is None:
            raise ConsoleLinkError("not attached")
        self._socket.sendall(encode({"type": HELLO, "token": token}))

    def close(self) -> None:
        if self._socket is not None:
            self._socket.close()
            self._socket = None

    def send(self, message: dict[str, Any]) -> None:
        if self._socket is None:
            raise ConsoleLinkError("not attached")
        if message.get("type") not in PERSON_TYPES:
            raise ConsoleLinkError(f"a person cannot send {message.get('type')!r}")
        self._socket.sendall(encode(message))

    def receive(self, timeout: float | None = None) -> dict[str, Any] | None:
        """One message, or None when the orchestrator closed the link."""
        if self._socket is None:
            raise ConsoleLinkError("not attached")
        self._socket.settimeout(timeout)
        while b"\n" not in self._buffer:
            chunk = self._socket.recv(65536)
            if not chunk:
                return None
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        if not line.strip():
            return self.receive(timeout)
        return decode(line, ORCHESTRATOR_TYPES)
