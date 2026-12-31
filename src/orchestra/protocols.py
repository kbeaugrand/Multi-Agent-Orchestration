"""A protocol is declared, and everything else is uniform (#236).

The stack had one way out - an HTTP proxy with a per-host allowlist - and a mailbox is not HTTP.
The owner asked for the system to be able to say "I will try SMTP and IMAP", and for adding the
next protocol to cost nothing but its declaration and its client.

So a protocol is a declaration here, in one place: its ports, its TLS requirement, the fields its
credential needs, and a closed list of operations it may perform. There is no generic "send these
bytes" - that would be a socket with extra steps - and a protocol nobody declared is refused
before any connection is opened, with a reason that names the variable which would allow it.

Three rules, and they are the whole design:

* **declared is not enabled**: ``ORCH_NET_PROTOCOLS`` lists what a deployment turns on, so a
  declaration can ship without opening anything;
* **the allowlist carries the protocol**: ``imap://imap.gmail.com:993`` is allowed for IMAP and
  nothing else, so a host reachable over HTTPS is not thereby reachable over IMAP;
* **one decision function**: :meth:`Protocols.decide` is what the proxy, the clients and the
  fetch door ask, so the allowlist cannot mean two things in two places.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from .webproxy import decide as decide_host
from .webproxy import parse_allowlist

#: The variable that lists which declared protocols a deployment enables.
ENV_PROTOCOLS = "ORCH_NET_PROTOCOLS"
#: The variable that lists the hosts a deployment may reach, per protocol.
ENV_ALLOWED = "ORCH_WEB_ALLOWED_HOSTS"


@dataclass(frozen=True)
class Limits:
    """What one session may cost, whatever the protocol."""

    max_bytes: int = 2_000_000
    max_operations: int = 200
    session_s: int = 120
    rate_per_minute: int = 20


@dataclass(frozen=True)
class Protocol:
    """One protocol, declared once. Nothing else in the code knows its name."""

    name: str
    ports: tuple[int, ...]
    tls: str = "required"
    fields: tuple[str, ...] = ()
    operations: tuple[str, ...] = ()
    limits: Limits = field(default_factory=Limits)

    def allows(self, operation: str) -> bool:
        """Whether this declaration lists an operation. A closed set, checked by the client."""
        return operation in self.operations

    def port(self, port: int | None = None) -> int | None:
        """The port to use: the one asked for when the declaration holds it, else the first."""
        if port is None:
            return self.ports[0] if self.ports else None
        return port if port in self.ports else None


#: The protocols this repository declares. HTTP and HTTPS are declarations like any other, which
#: is what makes the next protocol a declaration rather than a special case.
HTTP = Protocol(name="http", ports=(80,), tls="none", operations=("fetch",))
HTTPS = Protocol(name="https", ports=(443,), tls="required", operations=("fetch",))
IMAP = Protocol(
    name="imap",
    ports=(993, 143),
    tls="required",
    fields=("username", "password"),
    # A reader: no store, no expunge, no append. A reader cannot delete a person's mail.
    operations=("list", "search", "fetch"),
)
SMTP = Protocol(
    name="smtp",
    ports=(465, 587, 25),
    tls="starttls",
    fields=("username", "password"),
    operations=("send",),
)
DECLARED: tuple[Protocol, ...] = (HTTP, HTTPS, IMAP, SMTP)


@dataclass(frozen=True)
class Decision:
    """Whether a protocol call may be attempted, and why not when it may not."""

    allowed: bool
    layer: str
    reason: str
    fix: str = ""

    def as_dict(self) -> dict[str, object]:
        return {"allowed": self.allowed, "layer": self.layer, "reason": self.reason,
                "fix": self.fix}


def _split(entry: str) -> tuple[str, str]:
    """``imap://imap.gmail.com:993`` into ("imap", "imap.gmail.com:993").

    An entry with no scheme is what the web allowlist has always meant, and it keeps meaning
    exactly that.
    """
    text = entry.strip().lower()
    if "://" in text:
        scheme, _, rest = text.partition("://")
        return scheme.strip(), rest.strip()
    return "", text


def _host_port(entry: str) -> tuple[str, int | None]:
    """``imap.gmail.com:993`` into (imap.gmail.com, 993); a bare host has no port."""
    host, _, port = entry.rpartition(":")
    if not host or not port.isdigit():
        return entry.strip("[]").strip(), None
    return host.strip("[]").strip(), int(port)


class Protocols:
    """The declarations a deployment runs with, and the one decision function over them."""

    def __init__(
        self,
        declared: tuple[Protocol, ...] = DECLARED,
        *,
        enabled: tuple[str, ...] | None = None,
    ) -> None:
        self._declared = {protocol.name: protocol for protocol in declared}
        self._enabled = (
            tuple(self._declared) if enabled is None
            else tuple(name.strip().lower() for name in enabled)
        )

    @classmethod
    def from_env(cls, environment: Mapping[str, str] | None = None) -> Protocols:
        """What this deployment declares and enables, from ``ORCH_NET_PROTOCOLS``."""
        env = os.environ if environment is None else environment
        raw = str(env.get(ENV_PROTOCOLS, "")).strip()
        if not raw:
            # Nothing named means the web alone, which is what every deployment did before
            # protocols existed: an upgrade must not open a mailbox port by itself.
            return cls(enabled=("http", "https"))
        names = tuple(
            part.strip().lower() for part in raw.replace(";", ",").split(",") if part.strip()
        )
        return cls(enabled=names)

    @property
    def declared(self) -> tuple[Protocol, ...]:
        return tuple(self._declared.values())

    @property
    def enabled(self) -> tuple[str, ...]:
        return self._enabled

    def get(self, name: str) -> Protocol | None:
        return self._declared.get(name.strip().lower())

    def with_protocol(self, protocol: Protocol) -> Protocols:
        """The same deployment plus one declaration - what a test drives a toy protocol through."""
        return Protocols((*self.declared, protocol), enabled=(*self._enabled, protocol.name))

    def allowlist_for(self, protocol: str, allowlist: str) -> str:
        """The entries of an allowlist that were written for this protocol.

        A ``scheme://host:port`` entry means that protocol and no other, so a host allowed for
        HTTPS is not thereby allowed for IMAP. A bare ``host:port`` entry means the web, which is
        what the allowlist meant before protocols existed.
        """
        kept: list[str] = []
        for chunk in allowlist.replace(";", ",").split(","):
            scheme, rest = _split(chunk)
            if not rest:
                continue
            if scheme == protocol or not scheme and protocol in {"http", "https"}:
                kept.append(rest)
        return ",".join(kept)

    def decide(
        self,
        protocol: str,
        host: str,
        port: int | None = None,
        *,
        allowlist: str = "",
    ) -> Decision:
        """Whether one call may be attempted: declared, enabled, ported, and allowed for its
        protocol. Four questions, in the order a person would ask them.
        """
        name = protocol.strip().lower()
        declared = self._declared.get(name)
        if declared is None:
            return Decision(
                False, "protocol",
                f"{name or 'no protocol'} is not a declared protocol",
                f"{ENV_PROTOCOLS} can only enable a protocol this repository declares: "
                + ", ".join(sorted(self._declared)),
            )
        if name not in self._enabled:
            return Decision(
                False, "protocol",
                f"{name} is declared but not enabled in this deployment",
                f"add {name} to {ENV_PROTOCOLS}",
            )
        chosen = declared.port(port)
        if chosen is None:
            return Decision(
                False, "protocol",
                f"{name} does not use port {port}",
                f"use one of {', '.join(str(number) for number in declared.ports)} for {name}",
            )
        narrowed = self.allowlist_for(name, allowlist)
        allowed, why = decide_host(parse_allowlist(narrowed), host, chosen)
        if not allowed:
            return Decision(
                False, "allowlist", f"{name}: {why}",
                f"add {name}://{host}:{chosen} to {ENV_ALLOWED} (the scheme makes the entry "
                f"protocol-specific; a bare host:port entry allows the web only)",
            )
        return Decision(True, "", why)
