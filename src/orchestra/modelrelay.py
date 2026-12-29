"""A TCP relay with one fixed destination: the model server.

``orchestra-llm`` sits on an ``internal: true`` network, which has no gateway. On
Docker Desktop ``host-gateway`` resolves to an address outside that network, so the
model is unreachable ("Network is unreachable"). The relay joins both the internal
network, under the alias the base URL names, and an ordinary bridge. The
orchestrator still has no route out; the relay has one, and it only ever dials the
host and port taken from ``ORCH_BASE_URL`` - nothing the client sends can change it.

It relays bytes, not HTTP: no body is buffered, no header is parsed, and there is no
idle timeout, because a local model can take minutes to answer.
"""

from __future__ import annotations

import contextlib
import socket
import socketserver
import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

DEFAULT_PORTS = {"http": 80, "https": 443}


def target_from_base_url(base_url: str) -> tuple[str, int]:
    """``http://host.docker.internal:1234/v1`` -> ``("host.docker.internal", 1234)``."""
    parsed = urlparse(base_url.strip())
    host = parsed.hostname or ""
    if not host:
        raise ValueError(f"ORCH_BASE_URL has no host: {base_url!r}")
    port = parsed.port or DEFAULT_PORTS.get(parsed.scheme.lower())
    if port is None:
        raise ValueError(f"ORCH_BASE_URL has no port and an unknown scheme: {base_url!r}")
    return host, port


def _pipe(source: socket.socket, target: socket.socket) -> None:
    """Copy one direction until EOF, then half-close so the other direction finishes."""
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            target.sendall(data)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            target.shutdown(socket.SHUT_WR)


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        relay: Relay = self.server.relay  # type: ignore[attr-defined]
        client: socket.socket = self.request
        peer = f"{self.client_address[0]}:{self.client_address[1]}"
        try:
            upstream = socket.create_connection(relay.target, timeout=relay.connect_timeout)
        except OSError as exc:
            relay.record({"peer": peer, "target": relay.target_text, "ok": False, "reason": str(exc)})
            return
        upstream.settimeout(None)
        relay.record({"peer": peer, "target": relay.target_text, "ok": True})
        try:
            back = threading.Thread(target=_pipe, args=(upstream, client), daemon=True)
            back.start()
            _pipe(client, upstream)
            back.join()
        finally:
            upstream.close()


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


class Relay:
    """Listen on ``listen``, connect every client to ``target``, and to nothing else."""

    def __init__(
        self,
        target: tuple[str, int],
        record: Callable[[dict[str, Any]], None],
        listen: tuple[str, int] = ("127.0.0.1", 0),
        connect_timeout: float = 10.0,
    ) -> None:
        self.target = target
        self.target_text = f"{target[0]}:{target[1]}"
        self.record = record
        self.connect_timeout = connect_timeout
        self._server = _Server(listen, _Handler)
        self._server.relay = self  # type: ignore[attr-defined]
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        host, port = self._server.server_address[:2]
        return str(host), int(port)

    def start(self) -> Relay:
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
