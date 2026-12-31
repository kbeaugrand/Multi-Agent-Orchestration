"""A plan that needs a mailbox asks for the credential first (#312, option B).

The lead cannot invent a credential: it answers with a credential ask, the person gets a link,
and the run asks it again with the request id. These tests drive that through the real plan loop,
the real request store and the real link, and only simulate the person at the vault page.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestra import credential_flow
from orchestra.agents.lead import Lead
from orchestra.registry import Registry

ASK = json.dumps(
    {
        "credential": {
            "site": "gmail.com",
            "fields": ["username", "password"],
            "reason": "read the three most recent invoices",
        }
    }
)


class _Provider:
    """Answers with what it is given; a callable answer sees the prompt it is answering."""

    def __init__(self, *replies: object) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []

    def complete(self, *, tag: str, system: str, user: str, model: str, metadata: object = None):  # noqa: ANN001, ARG002
        self.prompts.append(user)
        answer = self.replies.pop(0) if self.replies else json.dumps({"units": []})
        text = answer(user) if callable(answer) else str(answer)
        return SimpleNamespace(text=text, model=model, tokens_in=1, tokens_out=1)


class _Console:
    def __init__(self) -> None:
        self.session = object()
        self.sent: list[dict] = []

    def notify(self, message: dict) -> bool:
        self.sent.append(message)
        return True


def _plan_with(request_id: str) -> str:
    return json.dumps(
        {
            "units": [
                {
                    "id": "read-the-inbox",
                    "objective": "Read the three most recent invoices in the mailbox and summarise them.",
                    "deliverable": "runs/r1/artifacts/invoices.md",
                    "acceptance": ["the summary names three invoices with their amounts"],
                    "allowed_tools": ["workspace.write", "mail.search", "mail.fetch"],
                    "out_of_scope": ["sending anything"],
                    "protocols": [
                        {
                            "protocol": "imap",
                            "host": "imap.gmail.com",
                            "port": 993,
                            "operations": ["list", "search", "fetch"],
                            "credential": request_id,
                        }
                    ],
                }
            ]
        }
    )


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        (root / "workspace" / "runs" / "r1").mkdir(parents=True)
        self.queue = root / "queue"
        self.queue.mkdir()
        self.registry = Registry(root / "workspace" / "runs" / "r1" / "registry.sqlite", "r1")
        self.lead = Lead.__new__(Lead)
        self.lead.task = "read my gmail and summarise the last three invoices"
        self.lead.registry = self.registry
        self.lead.log = mock.Mock()
        self.lead.catalog = mock.MagicMock()
        self.lead.budget = mock.Mock()
        self.lead.sandbox = mock.Mock()
        self.lead.sandbox.listdir.return_value = []
        self.lead.run_dir = "runs/r1"
        self.console = _Console()
        self.lead.console = self.console
        self.lead.responder = None
        self.lead.config = SimpleNamespace(
            max_units=4, max_workers=2, run_id="r1", model_lead="lead-model",
            console_timeout_s=2, mcp_dir=None, mcp_index=None,
            queue_dir=str(self.queue), credential_wait_s=5.0,
        )

    def tearDown(self) -> None:
        self.registry.close()
        self._tmp.cleanup()

    def events(self, kind: str) -> list[dict]:
        rows = self.registry._conn.execute(  # noqa: SLF001 - reading the log is the assertion
            "SELECT payload FROM events WHERE kind=? ORDER BY seq", (kind,)
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def person_fills_the_page(self) -> None:
        """The person opens the link and submits it: the store is what changes, nothing else."""
        real = credential_flow.ask

        def ask_then_fill(**kwargs):  # noqa: ANN003, ANN202
            request = real(**kwargs)
            credential_flow.store(self.queue).fulfil(request.id)
            return request

        patcher = mock.patch.object(credential_flow, "ask", side_effect=ask_then_fill)
        patcher.start()
        self.addCleanup(patcher.stop)


class PlanTest(_Base):
    def test_the_plan_asks_for_the_credential_then_uses_the_id(self) -> None:
        self.person_fills_the_page()
        provider = _Provider(ASK, lambda prompt: _plan_with(_id_in(prompt)))
        self.lead.provider = provider
        plan = self.lead.plan()
        self.assertIsInstance(plan, list)
        self.assertEqual(len(plan[0].protocols), 1)
        grant = plan[0].protocols[0]
        self.assertEqual((grant.protocol, grant.host, grant.port), ("imap", "imap.gmail.com", 993))
        self.assertTrue(grant.credential)
        self.assertIn(grant.credential, provider.prompts[1])  # the id came back in the second prompt
        self.assertEqual(len(self.events("credential_asked")), 1)
        self.assertEqual(len(self.events("credential_answered")), 1)
        links = [item for item in self.console.sent if item.get("type") == "say"]
        self.assertTrue(links)
        self.assertIn("http", links[0]["text"])  # the person got a link, not a value

    def test_without_a_wait_the_link_is_the_answer(self) -> None:
        self.lead.config.credential_wait_s = 0.0
        self.lead.provider = _Provider(ASK)
        answer = self.lead.plan()
        self.assertIsInstance(answer, str)
        self.assertIn("http", answer)
        self.assertEqual(len(self.events("credential_unanswered")), 1)

    def test_a_second_ask_is_not_made(self) -> None:
        self.person_fills_the_page()
        self.lead.provider = _Provider(ASK, ASK)
        answer = self.lead.plan()
        self.assertIsInstance(answer, str)
        self.assertIn("http", answer)

    def test_a_deployment_with_no_page_says_so_instead_of_planning_a_mailbox(self) -> None:
        self.lead.config.queue_dir = ""
        self.lead.provider = _Provider(ASK)
        answer = self.lead.plan()
        self.assertIsInstance(answer, str)
        self.assertIn("credential", answer.lower())
        self.assertEqual(self.events("credential_asked")[0].get("refused") is not None, True)


def _id_in(prompt: str) -> str:
    """The request id the second prompt carries, as the model would read it."""
    marker = '"request_id": "'
    start = prompt.rindex(marker) + len(marker)
    return prompt[start:].split('"', 1)[0]


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
