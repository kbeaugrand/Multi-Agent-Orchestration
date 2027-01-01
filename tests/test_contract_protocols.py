"""A contract declares the services a unit may speak to, and the validator holds it (#236).

The declaration is the authority: a grant may only ask for operations the protocol lists, on a
port it uses, with the credential the person saved. "Send to anyone" is the one thing a contract
must never be able to say.
"""

from __future__ import annotations

import unittest

from orchestra.contracts import ContractError, TaskContract, parse_protocol_grants


def contract(**extra: object) -> TaskContract:
    base = {
        "id": "read-the-mailbox",
        "objective": "Read the mailbox and summarise the three most recent invoices.",
        "deliverable": "runs/r1/artifacts/mail.md",
        "acceptance": ["the summary names three messages"],
        "allowed_tools": ["workspace.write"],
        "out_of_scope": ["sending anything"],
    }
    base.update(extra)
    return TaskContract.from_dict(base, run_id="r1")


class GrantTest(unittest.TestCase):
    def test_a_reader_grant_is_read_and_rendered(self) -> None:
        built = contract(
            protocols=[
                {
                    "protocol": "imap", "host": "imap.example.com", "port": 993,
                    "operations": ["list", "search", "fetch"], "credential": "req-abc123",
                }
            ]
        )
        self.assertEqual(len(built.protocols), 1)
        grant = built.protocols[0]
        self.assertEqual((grant.protocol, grant.host, grant.port), ("imap", "imap.example.com", 993))
        self.assertEqual(grant.operations, ("list", "search", "fetch"))
        self.assertIn("imap://imap.example.com:993", built.to_markdown())
        self.assertEqual(built.to_dict()["protocols"][0]["host"], "imap.example.com")

    def test_no_grant_is_the_normal_contract(self) -> None:
        built = contract()
        self.assertEqual(built.protocols, ())
        self.assertNotIn("Protocols", built.to_markdown())
        self.assertNotIn("protocols", built.to_dict())

    def test_a_sender_names_its_recipients(self) -> None:
        built = contract(
            protocols=[
                {
                    "protocol": "smtp", "host": "smtp.example.com", "port": 587,
                    "operations": ["send"], "recipients": ["you@example.com"], "credential": "req-1",
                }
            ]
        )
        self.assertEqual(built.protocols[0].recipients, ("you@example.com",))
        self.assertIn("to you@example.com", built.to_markdown())

    def test_a_sender_that_names_nobody_is_refused(self) -> None:
        with self.assertRaises(ContractError) as caught:
            contract(
                protocols=[
                    {"protocol": "smtp", "host": "smtp.example.com", "port": 587,
                     "operations": ["send"], "credential": "req-1"}
                ]
            )
        self.assertIn("must name the recipients", str(caught.exception))

    def test_an_operation_the_protocol_does_not_list_is_refused(self) -> None:
        with self.assertRaises(ContractError) as caught:
            contract(
                protocols=[
                    {"protocol": "imap", "host": "imap.example.com", "port": 993,
                     "operations": ["store"], "credential": "req-1"}
                ]
            )
        self.assertIn("may not store", str(caught.exception))
        self.assertIn("list, search, fetch", str(caught.exception))

    def test_a_port_the_protocol_does_not_use_is_refused(self) -> None:
        with self.assertRaises(ContractError) as caught:
            contract(
                protocols=[
                    {"protocol": "imap", "host": "imap.example.com", "port": 22,
                     "operations": ["list"], "credential": "req-1"}
                ]
            )
        self.assertIn("not a port imap uses", str(caught.exception))

    def test_an_undeclared_protocol_is_refused_and_names_the_declared_ones(self) -> None:
        with self.assertRaises(ContractError) as caught:
            contract(
                protocols=[{"protocol": "ftp", "host": "ftp.example.com", "port": 21,
                            "operations": ["list"]}]
            )
        self.assertIn("not a declared protocol", str(caught.exception))
        self.assertIn("imap", str(caught.exception))

    def test_the_web_is_not_a_protocol_grant(self) -> None:
        with self.assertRaises(ContractError) as caught:
            contract(
                protocols=[{"protocol": "https", "host": "example.com", "port": 443,
                            "operations": ["fetch"]}]
            )
        self.assertIn("use the web tools", str(caught.exception))

    def test_a_url_is_not_a_hostname(self) -> None:
        for host in ("https://imap.example.com", "imap.example.com/x", "imap.example.com:993", ""):
            with self.subTest(host=host), self.assertRaises(ContractError) as caught:
                contract(
                    protocols=[{"protocol": "imap", "host": host, "port": 993,
                                "operations": ["list"], "credential": "req-1"}]
                )
            self.assertIn("plain hostname", str(caught.exception))

    def test_a_credential_is_required_when_the_protocol_asks_for_one(self) -> None:
        with self.assertRaises(ContractError) as caught:
            contract(
                protocols=[{"protocol": "imap", "host": "imap.example.com", "port": 993,
                            "operations": ["list"]}]
            )
        self.assertIn("needs a credential request id", str(caught.exception))

    def test_a_grant_cannot_name_a_field_it_invented(self) -> None:
        with self.assertRaises(ContractError) as caught:
            contract(
                protocols=[{"protocol": "imap", "host": "imap.example.com", "port": 993,
                            "operations": ["list"], "credential": "req-1", "password": "hunter2"}]
            )
        self.assertIn("may not name", str(caught.exception))

    def test_the_same_service_twice_is_refused(self) -> None:
        grant = {"protocol": "imap", "host": "imap.example.com", "port": 993,
                 "operations": ["list"], "credential": "req-1"}
        with self.assertRaises(ContractError) as caught:
            contract(protocols=[grant, dict(grant)])
        self.assertIn("granted twice", str(caught.exception))

    def test_recipients_on_a_reader_are_refused(self) -> None:
        with self.assertRaises(ContractError) as caught:
            contract(
                protocols=[{"protocol": "imap", "host": "imap.example.com", "port": 993,
                            "operations": ["list"], "credential": "req-1",
                            "recipients": ["you@example.com"]}]
            )
        self.assertIn("must not name recipients", str(caught.exception))

    def test_a_bad_address_is_refused(self) -> None:
        with self.assertRaises(ContractError) as caught:
            contract(
                protocols=[{"protocol": "smtp", "host": "smtp.example.com", "port": 587,
                            "operations": ["send"], "recipients": ["not an address"],
                            "credential": "req-1"}]
            )
        self.assertIn("is not an email address", str(caught.exception))

    def test_a_grant_that_is_not_an_object_is_refused(self) -> None:
        with self.assertRaises(ContractError):
            parse_protocol_grants(["imap://imap.example.com:993"])


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
