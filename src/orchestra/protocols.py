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
* **one decision function**: :meth:`Protocols.decide` answers for every protocol. The web proxy
  and ``webfetch`` still call :func:`orchestra.webproxy.decide` directly; moving them here is the
  next slice of #236. The clients of the other protocols are in ``netclients.py``.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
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
    #: Ports that speak TLS from the first byte; on the others a client upgrades with STARTTLS.
    tls_ports: tuple[int, ...] = ()
    #: Whether the port is part of the protocol at all. A mailbox is on 993 or 143; a page can
    #: be on any port the allowlist names, so for the web the allowlist decides and ``ports``
    #: only holds the defaults.
    any_port: bool = False

    def allows(self, operation: str) -> bool:
        """Whether this declaration lists an operation. A closed set, checked by the client."""
        return operation in self.operations

    def port(self, port: int | None = None) -> int | None:
        """The port to use: the one asked for when the declaration holds it, else the first.

        ``any_port`` is for a protocol whose port is not part of its identity - the web, where
        a page can be on 8080 as easily as on 80. There the allowlist entry names the port, and
        this function must not narrow it: the proxy has always tunnelled to whatever port the
        allowlist named (#236).
        """
        if port is None:
            return self.ports[0] if self.ports else None
        if self.any_port:
            return port
        return port if port in self.ports else None


#: The protocols this repository declares. HTTP and HTTPS are declarations like any other, which
#: is what makes the next protocol a declaration rather than a special case.
HTTP = Protocol(name="http", ports=(80,), tls="none", operations=("fetch",), any_port=True)
HTTPS = Protocol(name="https", ports=(443,), tls="required", operations=("fetch",), any_port=True)
IMAP = Protocol(
    name="imap",
    ports=(993, 143),
    tls="required",
    fields=("username", "password"),
    # A reader: no store, no expunge, no append. A reader cannot delete a person's mail.
    operations=("list", "search", "fetch"),
    tls_ports=(993,),
)
SMTP = Protocol(
    name="smtp",
    ports=(465, 587, 25),
    tls="starttls",
    fields=("username", "password"),
    operations=("send",),
    tls_ports=(465,),
)
DECLARED: tuple[Protocol, ...] = (HTTP, HTTPS, IMAP, SMTP)
#: What is enabled when a deployment names nothing: the web, as before protocols existed.
WEB: tuple[str, ...] = (HTTP.name, HTTPS.name)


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
            WEB if enabled is None else tuple(name.strip().lower() for name in enabled)
        )

    @classmethod
    def from_env(cls, environment: Mapping[str, str] | None = None) -> Protocols:
        """What this deployment declares and enables, from ``ORCH_NET_PROTOCOLS``."""
        env = os.environ if environment is None else environment
        raw = str(env.get(ENV_PROTOCOLS, "")).strip()
        if not raw:
            # Nothing named means the web alone, which is what every deployment did before
            # protocols existed: an upgrade must not open a mailbox port by itself.
            return cls()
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

        A bare ``host:port`` entry means the web, which is what the allowlist meant before
        protocols existed and the only form the web proxy reads. Every other protocol needs a
        ``scheme://host:port`` entry, so a host allowed for HTTPS is not thereby allowed for IMAP.
        """
        kept: list[str] = []
        for chunk in allowlist.replace(";", ",").split(","):
            scheme, rest = _split(chunk)
            if not rest:
                continue
            if scheme == ("" if protocol in WEB else protocol):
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
            entry = f"{host}:{chosen}" if name in WEB else f"{name}://{host}:{chosen}"
            # The web's reason stays exactly what it was: a person reading it already knows
            # which door they knocked on, and every message the deployment ever printed says
            # it this way. For a protocol, naming it is what makes the reason unambiguous.
            return Decision(
                False, "allowlist", why if name in WEB else f"{name}: {why}",
                f"add {entry} to {ENV_ALLOWED}",
            )
        return Decision(True, "", why)

    def tunnel(self, host: str, port: int, *, allowlist: str) -> tuple[str, str] | None:
        """For the proxy: which non-web protocol admits a tunnel here, and why. None if none.

        The proxy sees a host and a port, not a protocol, so it asks every enabled one. The web
        keeps its own rules in the proxy and is not answered here.
        """
        for name in self._enabled:
            if name in WEB:
                continue
            decision = self.decide(name, host, port, allowlist=allowlist)
            if decision.allowed:
                return name, decision.reason
        return None


def tunnel_rule(environment: Mapping[str, str] | None = None) -> Callable[[str, int], tuple[str, str] | None]:
    """The proxy's second question, bound to this deployment's protocols and allowlist."""
    env = os.environ if environment is None else environment
    protocols = Protocols.from_env(env)
    allowlist = str(env.get(ENV_ALLOWED, ""))
    return lambda host, port: protocols.tunnel(host, port, allowlist=allowlist)
