"""A protocol is declared once, and the decision is the same for every one of them (#236).

The owner asked for the system to be able to say "I will try SMTP and IMAP" instead of having one
HTTP-shaped way out. What is asserted here: a protocol nobody declared is refused before anything
is opened, declaring one does not enable it, the allowlist carries the protocol so a host reachable
over HTTPS is not thereby reachable over IMAP, an operation a declaration does not list is refused
by the declaration, and a third protocol needs nothing but its own declaration.
"""

from __future__ import annotations

import unittest

from orchestra.protocols import (
    DECLARED,
    HTTP,
    IMAP,
    SMTP,
    Limits,
    Protocol,
    Protocols,
)
from orchestra.webproxy import decide, parse_allowlist
from orchestra.webrefusal import LAYERS


class DeclarationTest(unittest.TestCase):
    def test_http_and_https_are_declarations_like_any_other(self) -> None:
        names = [protocol.name for protocol in DECLARED]
        self.assertEqual(names[:2], ["http", "https"])
        self.assertIn("imap", names)
        self.assertIn("smtp", names)

    def test_imap_is_a_reader_and_says_so(self) -> None:
        self.assertTrue(IMAP.allows("list"))
        self.assertTrue(IMAP.allows("fetch"))
        for forbidden in ("store", "expunge", "append", "delete"):
            with self.subTest(operation=forbidden):
                self.assertFalse(IMAP.allows(forbidden))

    def test_smtp_sends_and_does_nothing_else(self) -> None:
        self.assertTrue(SMTP.allows("send"))
        self.assertFalse(SMTP.allows("relay"))
        self.assertFalse(SMTP.allows("list"))

    def test_a_credential_declares_the_fields_it_needs(self) -> None:
        self.assertEqual(IMAP.fields, ("username", "password"))
        self.assertEqual(HTTP.fields, ())

    def test_the_protocol_layer_is_in_the_refusal_vocabulary(self) -> None:
        self.assertIn("protocol", LAYERS)
        # Outermost first: a protocol refusal happens before the allowlist is even consulted.
        self.assertLess(LAYERS.index("protocol"), LAYERS.index("allowlist"))


class EnablementTest(unittest.TestCase):
    def test_nothing_named_means_the_web_alone(self) -> None:
        protocols = Protocols.from_env({})
        self.assertEqual(protocols.enabled, ("http", "https"))
        decision = protocols.decide("imap", "imap.gmail.com", 993, allowlist="imap://imap.gmail.com:993")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.layer, "protocol")
        self.assertIn("ORCH_NET_PROTOCOLS", decision.fix)

    def test_declaring_is_not_enabling(self) -> None:
        protocols = Protocols.from_env({"ORCH_NET_PROTOCOLS": "http,https"})
        self.assertIsNotNone(protocols.get("imap"))
        self.assertFalse(
            protocols.decide("imap", "imap.gmail.com", 993, allowlist="imap://imap.gmail.com:993").allowed
        )

    def test_enabling_a_declared_protocol_allows_it(self) -> None:
        protocols = Protocols.from_env({"ORCH_NET_PROTOCOLS": "http,https,imap,smtp"})
        decision = protocols.decide("imap", "imap.gmail.com", 993, allowlist="imap://imap.gmail.com:993")
        self.assertTrue(decision.allowed, decision.reason)

    def test_enabling_an_undeclared_protocol_still_refuses_it(self) -> None:
        protocols = Protocols.from_env({"ORCH_NET_PROTOCOLS": "http,https,gopher"})
        decision = protocols.decide("gopher", "gopher.example.com", 70, allowlist="gopher.example.com:70")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.layer, "protocol")
        self.assertIn("not a declared protocol", decision.reason)


class AllowlistTest(unittest.TestCase):
    def setUp(self) -> None:
        self.protocols = Protocols.from_env({"ORCH_NET_PROTOCOLS": "http,https,imap,smtp"})

    def test_a_host_allowed_for_https_is_not_allowed_for_imap(self) -> None:
        decision = self.protocols.decide(
            "imap", "imap.gmail.com", 993, allowlist="imap.gmail.com:443"
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.layer, "allowlist")
        self.assertIn("ORCH_WEB_ALLOWED_HOSTS", decision.fix)

    def test_an_entry_carries_its_protocol(self) -> None:
        allowlist = "example.com,imap://imap.gmail.com:993,smtp://smtp.gmail.com:587"
        self.assertTrue(self.protocols.decide("imap", "imap.gmail.com", 993, allowlist=allowlist).allowed)
        self.assertTrue(self.protocols.decide("smtp", "smtp.gmail.com", 587, allowlist=allowlist).allowed)
        self.assertTrue(self.protocols.decide("https", "example.com", 443, allowlist=allowlist).allowed)

    def test_the_suggested_web_fix_is_a_form_the_proxy_reads(self) -> None:
        refused = self.protocols.decide("https", "example.com", 443, allowlist="")
        self.assertEqual(refused.fix, "add example.com:443 to ORCH_WEB_ALLOWED_HOSTS")
        entry = refused.fix.split()[1]
        self.assertTrue(decide(parse_allowlist(entry), "example.com", 443)[0])
        # The proxy skips a scheme entry, so the decision must not accept it for the web either.
        self.assertFalse(
            self.protocols.decide("https", "example.com", 443, allowlist="https://example.com").allowed
        )

    def test_a_bare_constructor_is_closed_to_mail(self) -> None:
        self.assertEqual(Protocols().enabled, ("http", "https"))

    def test_the_imap_entry_does_not_open_smtp(self) -> None:
        decision = self.protocols.decide(
            "smtp", "imap.gmail.com", 587, allowlist="imap://imap.gmail.com:993"
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.layer, "allowlist")

    def test_a_suffix_entry_keeps_working(self) -> None:
        decision = self.protocols.decide(
            "imap", "mail.example.com", 993, allowlist="imap://.example.com"
        )
        self.assertTrue(decision.allowed, decision.reason)

    def test_a_port_the_declaration_does_not_use_is_refused(self) -> None:
        decision = self.protocols.decide(
            "imap", "imap.gmail.com", 22, allowlist="imap://imap.gmail.com:993"
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.layer, "protocol")
        self.assertIn("993", decision.fix)

    def test_a_web_refusal_reads_as_it_always_did(self) -> None:
        """The message a person already knows does not gain a protocol prefix (#236)."""
        decision = self.protocols.decide("https", "example.com", 443, allowlist="")
        self.assertEqual(decision.reason, "empty allowlist: everything is refused")
        refused = self.protocols.decide("https", "example.com", 443, allowlist="other.example")
        self.assertEqual(refused.reason, "example.com:443 is not in ORCH_WEB_ALLOWED_HOSTS")
        # A mailbox names its protocol, because there the same host can be two different doors.
        mail = self.protocols.decide("imap", "example.com", 993, allowlist="example.com")
        self.assertTrue(mail.reason.startswith("imap: "))

    def test_the_web_is_not_narrowed_to_its_default_ports(self) -> None:
        """A page can be on 8080: the allowlist names the port, not the protocol (#236).

        The proxy has always tunnelled to whatever port an entry names, so a protocol layer
        that refused anything but 80 would have closed a door the deployment had opened.
        """
        decision = self.protocols.decide("http", "pages", 8080, allowlist="pages:8080")
        self.assertTrue(decision.allowed, decision.reason)
        # A mailbox is still on its own ports: the same entry does not make 8080 an IMAP port.
        refused = self.protocols.decide("imap", "pages", 8080, allowlist="imap://pages:8080")
        self.assertFalse(refused.allowed)
        self.assertEqual(refused.layer, "protocol")

    def test_an_empty_allowlist_allows_nothing(self) -> None:
        decision = self.protocols.decide("imap", "imap.gmail.com", 993, allowlist="")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.layer, "allowlist")


class ThirdProtocolTest(unittest.TestCase):
    """A third protocol needs nothing but its declaration: no proxy change, no decision change."""

    def test_a_toy_protocol_is_decided_by_the_same_function(self) -> None:
        echo = Protocol(
            name="echo",
            ports=(7000,),
            tls="none",
            fields=(),
            operations=("ping",),
            limits=Limits(max_bytes=1024, max_operations=2, session_s=5, rate_per_minute=1),
        )
        protocols = Protocols.from_env({}).with_protocol(echo)
        self.assertTrue(protocols.get("echo") is not None)
        self.assertTrue(protocols.decide("echo", "localhost", 7000, allowlist="echo://localhost:7000").allowed)
        self.assertFalse(protocols.decide("echo", "localhost", 7000, allowlist="localhost:7000").allowed)
        self.assertTrue(echo.allows("ping"))
        self.assertFalse(echo.allows("anything_else"))


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
