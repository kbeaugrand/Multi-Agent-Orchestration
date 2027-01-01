"""A forward proxy that decides per host, before any browser exists.

The browser that #8 will add is only defensible if the allowlist is enforced in
front of it, so the allowlist lives here, in one function, and everything else
asks it. Two rules keep it honest:

- an empty allowlist refuses everything. The failure mode of a missing setting
  must be "no web", never "all web".
- a refusal happens before a connection is opened. Nothing is resolved, nothing
  is dialled, and the decision is recorded with the host that was refused.
"""

from __future__ import annotations

import contextlib
import re
import socket
import socketserver
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

DEFAULT_PORTS = {"http": 80, "https": 443}

HOSTPORT = re.compile(r"^(?P<host>[^:/]+|\[[0-9a-fA-F:]+\])(?::(?P<port>\d{1,5}))?$")
REQUEST_LINE = re.compile(r"^(?P<method>[A-Z]+)\s+(?P<target>\S+)\s+HTTP/(?P<version>\d\.\d)$")
ABSOLUTE_URL = re.compile(r"^(?P<scheme>https?)://(?P<hostport>[^/]+)(?P<path>/.*)?$", re.IGNORECASE)


@dataclass(frozen=True)
class Rule:
    """One allowlist entry: a host, optionally a port, optionally a suffix."""

    host: str
    port: int | None = None
    suffix: bool = False

    def as_text(self) -> str:
        prefix = "." if self.suffix else ""
        port = f":{self.port}" if self.port is not None else ""
        return f"{prefix}{self.host}{port}"


def parse_allowlist(raw: str) -> list[Rule]:
    """``example.com,.docs.example.com,api.internal:8443`` into rules."""
    rules: list[Rule] = []
    for chunk in raw.replace(";", ",").split(","):
        entry = chunk.strip().lower()
        if not entry:
            continue
        suffix = entry.startswith(".")
        entry = entry.lstrip(".")
        match = HOSTPORT.match(entry)
        if not match:
            continue
        rules.append(
            Rule(
                host=match.group("host").strip("[]"),
                port=int(match.group("port")) if match.group("port") else None,
                suffix=suffix,
            )
        )
    return rules


def decide(rules: list[Rule], host: str, port: int) -> tuple[bool, str]:
    """The whole guarantee: allowed or not, and why, for one host and port."""
    if not rules:
        return False, "empty allowlist: everything is refused"
    wanted = host.strip().lower().rstrip(".")
    if not wanted:
        return False, "no host in the request"
    for rule in rules:
        if rule.port is not None and rule.port != port:
            continue
        if rule.suffix:
            if wanted == rule.host or wanted.endswith("." + rule.host):
                return True, f"matches {rule.as_text()}"
        elif wanted == rule.host:
            return True, f"matches {rule.as_text()}"
    return False, f"{wanted}:{port} is not in ORCH_WEB_ALLOWED_HOSTS"


def _read_headers(sock: socket.socket, limit: int = 64_000) -> tuple[bytes, bytes]:
    """Read until the blank line. Returns (head, leftover)."""
    buffer = b""
    while b"\r\n\r\n" not in buffer and len(buffer) < limit:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buffer += chunk
    head, _, rest = buffer.partition(b"\r\n\r\n")
    return head, rest


def _relay(source: socket.socket, target: socket.socket) -> None:
    try:
        while True:
            data = source.recv(8192)
            if not data:
                break
            target.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (source, target):
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)


class _Handler(socketserver.BaseRequestHandler):
    @property
    def proxy(self) -> Proxy:
        """The proxy that owns this connection; the server carries it."""
        return self.server.proxy  # type: ignore[attr-defined]

    def handle(self) -> None:  # pragma: no cover - exercised through the proxy in tests
        client: socket.socket = self.request
        client.settimeout(10)
        try:
            head, rest = _read_headers(client)
        except OSError:
            return
        if not head:
            return
        lines = head.decode("latin-1").split("\r\n")
        match = REQUEST_LINE.match(lines[0].strip())
        if not match:
            client.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            return
        method = match.group("method").upper()
        target = match.group("target")
        if method == "CONNECT":
            self._connect(client, target, lines[1:])
            return
        self._plain(client, method, target, lines[1:], rest)

    # -- the two shapes of a proxy request ---------------------------------
    def _connect(self, client: socket.socket, target: str, headers: list[str]) -> None:
        parsed = HOSTPORT.match(target)
        if not parsed:
            client.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            return
        host = parsed.group("host").strip("[]")
        port = int(parsed.group("port") or 443)
        allowed, reason = decide(self.proxy.rules, host, port)
        step = {"method": "CONNECT", "host": host, "port": port}
        if not allowed and self.proxy.tunnels is not None:
            other = self.proxy.tunnels(host, port)
            if other is not None:
                step["protocol"], reason = other
                allowed = True
        self.proxy.record({**step, "allowed": allowed, "reason": reason})
        if not allowed:
            client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return
        try:
            upstream = socket.create_connection((host, port), timeout=10)
        except OSError as exc:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            self.proxy.record({"method": "CONNECT", "host": host, "port": port, "allowed": False,
                               "reason": f"connection failed: {exc}"})
            return
        client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        outbound = threading.Thread(target=_relay, args=(client, upstream), daemon=True)
        outbound.start()
        with upstream:
            _relay(upstream, client)
            outbound.join(timeout=10)

    def _plain(
        self, client: socket.socket, method: str, target: str, headers: list[str], body: bytes
    ) -> None:
        parsed = ABSOLUTE_URL.match(target)
        if not parsed:
            client.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            return
        scheme = parsed.group("scheme").lower()
        hostport = HOSTPORT.match(parsed.group("hostport"))
        if not hostport:
            client.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            return
        host = hostport.group("host").strip("[]")
        port = int(hostport.group("port") or DEFAULT_PORTS[scheme])
        path = parsed.group("path") or "/"
        allowed, reason = decide(self.proxy.rules, host, port)
        self.proxy.record({"method": method, "host": host, "port": port, "allowed": allowed, "reason": reason})
        if not allowed:
            client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return
        try:
            upstream = socket.create_connection((host, port), timeout=10)
        except OSError:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            return
        try:
            kept = [line for line in headers if not line.lower().startswith("proxy-")]
            request = f"{method} {path} HTTP/1.1\r\n" + "\r\n".join(kept) + "\r\n\r\n"
            upstream.sendall(request.encode("latin-1") + body)
            _relay(upstream, client)
        finally:
            upstream.close()


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


class Proxy:
    """A forward proxy bound to loopback. Start it, point the browser at it, stop it."""

    def __init__(
        self,
        rules: list[Rule],
        record: Callable[[dict[str, Any]], None],
        host: str = "127.0.0.1",
        port: int = 0,
        tunnels: Callable[[str, int], tuple[str, str] | None] | None = None,
    ) -> None:
        #: What else may be tunnelled: the enabled non-web protocols (#236). None means nothing.
        self.tunnels = tunnels
        self.rules = rules
        self.record = record
        self._server = _Server((host, port), _Handler)
        self._server.proxy = self  # type: ignore[attr-defined]
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        host, port = self._server.server_address[:2]
        return str(host), int(port)

    def start(self) -> Proxy:
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
