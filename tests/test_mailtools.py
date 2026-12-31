"""A unit's mailbox door: the grant, the decision, the record, and nothing else (#236).

The client is a fake here on purpose: what this test is about is the seam between a contract and
a client - which grant is chosen, what a missing grant says, and that a refused call still leaves
a trace with the six columns.
"""

from __future__ import annotations

import unittest
from unittest import mock

from orchestra.contracts import ContractError, ProtocolGrant
from orchestra.mailtools import MailDenied, call, grants_for
from orchestra.netclients import Client, Result
from orchestra.protocols import Protocols


class FakeClient(Client):
    name = "imap"
    instances: list[FakeClient] = []
    #: Set on the class to make every login fail, without an instance attribute shadowing it.
    refuse_login = False

    def __init__(self, host, port=None, **options):  # noqa: ANN001, ANN003, D102 - a double
        super().__init__(host, port, **options)
        FakeClient.instances.append(self)
        self.ran: list[tuple[str, dict]] = []
        self.answer = Result(True, data=["1"], bytes=1)

    def _login(self) -> None:
        if FakeClient.refuse_login:
            raise __import__("orchestra.netclients", fromlist=["Refused"]).Refused("no login")

    def run(self, operation: str, args=None):  # noqa: ANN001, ANN201, D102 - a double
        self.ran.append((operation, dict(args or {})))
        return self.answer


IMAP_GRANT = ProtocolGrant(
    protocol="imap", host="imap.example.com", port=993,
    operations=("list", "search", "fetch"), credential="req-1",
)


def run(tool: str, grants, args=None, **options):  # noqa: ANN001, ANN201, ANN003
    recorded: list[dict] = []
    answer = call(
        tool, grants, args or {},
        protocols=options.pop("protocols", Protocols.from_env({"ORCH_NET_PROTOCOLS": "imap"})),
        allowlist=options.pop("allowlist", "imap://imap.example.com:993"),
        proxy=options.pop("proxy", "proxy:3128"),
        record=recorded.append,
        build=options.pop("build", {"imap": FakeClient}),
        read_credential=options.pop("read_credential", None),
        **options,
    )
    return answer, recorded


class GrantTest(unittest.TestCase):
    def setUp(self) -> None:
        FakeClient.instances = []

    def test_only_a_granted_operation_runs(self) -> None:
        answer, _ = run("mail.list", [IMAP_GRANT])
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(FakeClient.instances[0].ran, [("list", {})])

    def test_an_operation_the_contract_does_not_grant_is_refused(self) -> None:
        grant = ProtocolGrant(protocol="imap", host="imap.example.com", port=993,
                              operations=("list",), credential="req-1")
        with self.assertRaises(MailDenied) as caught:
            run("mail.fetch", [grant])
        self.assertIn("does not grant mail.fetch", str(caught.exception))
        self.assertEqual(FakeClient.instances, [])

    def test_a_contract_with_no_grant_at_all_says_so(self) -> None:
        with self.assertRaises(MailDenied) as caught:
            run("mail.send", [])
        self.assertIn("names none", str(caught.exception))

    def test_a_tool_that_is_not_a_mailbox_tool_is_refused(self) -> None:
        with self.assertRaises(MailDenied):
            run("mail.store", [IMAP_GRANT])

    def test_the_host_and_port_are_the_grant_s(self) -> None:
        run("mail.list", [IMAP_GRANT])
        client = FakeClient.instances[0]
        self.assertEqual((client.host, client.port), ("imap.example.com", 993))

    def test_a_refused_connection_answers_instead_of_raising(self) -> None:
        FakeClient.refuse_login = True
        try:
            answer, _ = run("mail.list", [IMAP_GRANT])
        finally:
            FakeClient.refuse_login = False
        self.assertFalse(answer["ok"])
        self.assertIn("no login", answer["refused"])

    def test_every_attempt_leaves_a_trace_with_the_six_columns(self) -> None:
        _, recorded = run("mail.list", [IMAP_GRANT])
        self.assertTrue(recorded)
        self.assertEqual(set(recorded[0]), {"protocol", "host", "port", "allowed", "reason"})

    def test_a_deployment_that_does_not_allow_the_host_refuses_before_dialling(self) -> None:
        answer, recorded = run("mail.list", [IMAP_GRANT], allowlist="imap://other.example:993")
        self.assertFalse(answer["ok"])
        self.assertIn("not in ORCH_WEB_ALLOWED_HOSTS", answer["refused"])
        self.assertEqual(FakeClient.instances[0].ran, [])  # nothing was attempted
        self.assertFalse(recorded[0]["allowed"])

    def test_the_grant_is_the_only_way_to_choose_a_service(self) -> None:
        self.assertEqual(grants_for([IMAP_GRANT], "search"), [IMAP_GRANT])
        self.assertEqual(grants_for([IMAP_GRANT], "send"), [])


class ToolboxTest(unittest.TestCase):
    """The seam the unit actually goes through: a tool name, a grant, and the refusal between."""

    def setUp(self) -> None:
        import tempfile
        from pathlib import Path

        from orchestra.sandbox import Sandbox

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        (root / "in").mkdir()
        (root / "ws").mkdir()
        self.sandbox = Sandbox(root / "ws", root / "in", 1024 * 1024)

    def toolbox(self, tools: tuple[str, ...], grants=(), **settings):  # noqa: ANN001, ANN003, ANN201
        from types import SimpleNamespace

        from orchestra.agents.worker import Toolbox

        config = SimpleNamespace(
            mcp_dir="",
            web_allowed_hosts=settings.get("allowlist", ""),
            web_proxy=settings.get("proxy", "proxy:3128"),
        )
        return Toolbox(tools, self.sandbox, None, config=config, protocols=tuple(grants))

    def test_a_unit_without_a_grant_is_refused_by_the_tool_itself(self) -> None:
        from orchestra.mailtools import MailDenied

        with self.assertRaises(MailDenied) as caught:
            self.toolbox(("mail.list",)).call("mail.list")
        self.assertIn("does not grant", str(caught.exception))

    def test_a_tool_the_runtime_does_not_know_is_refused_at_construction(self) -> None:
        from orchestra.agents.worker import ToolDenied

        with self.assertRaises(ToolDenied):
            self.toolbox(("mail.store",))

    def test_a_granted_tool_reaches_the_mailbox_path_and_the_deployment_refuses_it(self) -> None:
        # The protocol is enabled by the deployment, and the host is not in its allowlist: the
        # refusal has to come from the allowlist, not from the contract, which granted the call.
        with mock.patch.dict("os.environ", {"ORCH_NET_PROTOCOLS": "imap"}):
            answer = self.toolbox(("mail.list",), (IMAP_GRANT,)).call("mail.list")
        self.assertFalse(answer["ok"])
        self.assertIn("ORCH_WEB_ALLOWED_HOSTS", answer["refused"])


class DeclarationTest(unittest.TestCase):
    def test_a_mail_tool_is_a_known_tool_with_a_description(self) -> None:
        from orchestra.contracts import KNOWN_TOOLS, TOOL_DOCS

        for name in ("mail.list", "mail.search", "mail.fetch", "mail.send"):
            with self.subTest(name=name):
                self.assertIn(name, KNOWN_TOOLS)
                self.assertIn(name, TOOL_DOCS)

    def test_a_grant_that_asks_for_a_tool_the_worker_does_not_have_is_refused(self) -> None:
        from orchestra.contracts import TaskContract

        with self.assertRaises(ContractError):
            TaskContract.from_dict(
                {
                    "id": "read-mail", "objective": "Read the mailbox and list what is there.",
                    "deliverable": "runs/r1/artifacts/mail.md",
                    "acceptance": ["the list names three messages"],
                    "allowed_tools": ["mail.store"], "out_of_scope": ["sending"],
                },
                run_id="r1",
            )


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
