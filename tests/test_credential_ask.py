"""A person can ask for a credential link, instead of hitting a login wall mid-run (#234).

The owner typed "donne moi un lien pour que je stocke mon mot de passe gmail" and got advice
about password managers, because the only path to the credential page was a browser action that
met a sign-in. What is asserted here: the ask is understood, it becomes a request the page
serves, the answer carries the link and the field names and no value anywhere, asking twice
returns the same link, and every refusal names something a person can act on.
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
from orchestra.credential_request import RequestStore
from orchestra.registry import Registry


def ask_json(**overrides: object) -> str:
    asked = {"site": "gmail.com", "fields": ["username", "password"], "reason": "to read the mailbox"}
    asked.update(overrides)
    return json.dumps({"credential": asked})


class ParseAskTest(unittest.TestCase):
    def test_a_plain_ask_names_the_site_the_fields_and_the_reason(self) -> None:
        self.assertEqual(
            credential_flow.parse_ask(ask_json()),
            ("gmail.com", ("username", "password"), "to read the mailbox"),
        )

    def test_the_fields_default_to_the_sign_in_pair(self) -> None:
        site, fields, reason = credential_flow.parse_ask('{"credential": {"site": "github.com"}}')
        self.assertEqual((site, fields), ("github.com", ("username", "password")))
        self.assertIn("github.com", reason)

    def test_a_plan_that_is_not_a_credential_ask_is_left_alone(self) -> None:
        self.assertIsNone(credential_flow.parse_ask('{"reply": "bonjour"}'))
        self.assertIsNone(credential_flow.parse_ask("not json at all"))

    def test_a_site_that_is_not_a_host_is_refused_with_a_reason(self) -> None:
        for site in ("my gmail password", "gmail", "http://gmail.com", ""):
            with self.subTest(site=site):
                with self.assertRaises(credential_flow.FlowError) as caught:
                    credential_flow.parse_ask(ask_json(site=site))
                self.assertIn("host", str(caught.exception))

    def test_a_field_the_form_does_not_render_is_refused(self) -> None:
        with self.assertRaises(credential_flow.FlowError) as caught:
            credential_flow.parse_ask(ask_json(fields=["username", "secret_question"]))
        self.assertIn("cannot ask for secret_question", str(caught.exception))

    def test_an_unknown_key_is_refused(self) -> None:
        with self.assertRaises(credential_flow.FlowError):
            credential_flow.parse_ask(ask_json(value="hunter2"))


class ReuseTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.queue = Path(self._tmp.name) / "queue"
        self.queue.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def ask(self, **overrides: object):
        return credential_flow.ask(
            queue_dir=self.queue,
            site=str(overrides.get("site", "gmail.com")),
            fields=tuple(overrides.get("fields", ("username", "password"))),  # type: ignore[arg-type]
            run_id="r1",
            unit="lead",
            reason="to read the mailbox",
        )

    def test_asking_twice_while_the_first_waits_returns_the_same_link(self) -> None:
        first = self.ask()
        second = self.ask()
        self.assertEqual(first.id, second.id)
        self.assertEqual(len(RequestStore(self.queue / "vault-requests").pending()), 1)

    def test_a_different_site_is_a_different_request(self) -> None:
        first = self.ask()
        other = self.ask(site="github.com")
        self.assertNotEqual(first.id, other.id)

    def test_different_fields_are_a_different_request(self) -> None:
        first = self.ask()
        other = self.ask(fields=("token",))
        self.assertNotEqual(first.id, other.id)

    def test_reuse_can_be_turned_off(self) -> None:
        first = self.ask()
        second = credential_flow.ask(
            queue_dir=self.queue, site="gmail.com", fields=("username", "password"),
            run_id="r1", unit="lead", reason="again", reuse=False,
        )
        self.assertNotEqual(first.id, second.id)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        (root / "workspace" / "runs" / "r1").mkdir(parents=True)
        self.queue = root / "queue"
        self.queue.mkdir()
        self.registry = Registry(root / "workspace" / "runs" / "r1" / "registry.sqlite", "r1")
        self.lead = Lead.__new__(Lead)
        self.lead.task = "donne-moi un lien pour que je stocke mon mot de passe gmail"
        self.lead.registry = self.registry
        self.lead.log = mock.Mock()
        self.lead.catalog = mock.MagicMock()
        self.lead.budget = mock.Mock()
        self.lead.console = None
        self.lead.run_dir = "runs/r1"
        self.lead.config = SimpleNamespace(run_id="r1", model_lead="lead-model",
                                           queue_dir=str(self.queue))

    def tearDown(self) -> None:
        self.registry.close()
        self._tmp.cleanup()

    def asked(self) -> list[dict]:
        return [row["payload"] for row in self.registry.events() if row["kind"] == "credential_asked"]


class LeadCredentialTest(_Base):
    def test_the_answer_carries_the_link_the_site_and_the_fields(self) -> None:
        reply = self.lead._ask_for_a_credential(  # noqa: SLF001
            "gmail.com", ("username", "password"), "to read the mailbox"
        )
        request = RequestStore(self.queue / "vault-requests").pending()[0]
        self.assertIn("http://127.0.0.1:8099/", reply)
        self.assertIn(request.id, reply)
        self.assertIn("gmail.com", reply)
        self.assertIn("username, password", reply)
        # The person asked in French, so the reply is in French (#238's rule, applied here too).
        self.assertTrue(reply.startswith("Voici le lien"))
        self.assertEqual(self.asked()[0]["site"], "gmail.com")
        self.assertEqual(self.asked()[0]["request"], request.id)

    def test_no_advice_about_password_managers(self) -> None:
        reply = self.lead._ask_for_a_credential("gmail.com", ("username", "password"), "why")  # noqa: SLF001
        for advice in ("password manager", "gestionnaire de mots de passe", "keepass", "1password"):
            self.assertNotIn(advice, reply.lower())

    def test_the_reply_never_carries_a_value(self) -> None:
        reply = self.lead._ask_for_a_credential("gmail.com", ("username", "password"), "why")  # noqa: SLF001
        self.assertNotIn("hunter2", reply)
        self.assertNotIn("secret://", reply)

    def test_a_deployment_with_no_page_says_so_instead_of_handing_out_a_dead_link(self) -> None:
        self.lead.config = SimpleNamespace(run_id="r1", model_lead="lead-model", queue_dir="")
        reply = self.lead._ask_for_a_credential("gmail.com", ("username", "password"), "why")  # noqa: SLF001
        self.assertIn("cannot ask for a credential", reply)
        self.assertNotIn("http://", reply)
        self.assertIn("refused", self.asked()[0])

    def test_the_plan_route_answers_a_credential_ask_with_the_link(self) -> None:
        class Provider:
            name = "stub"

            def complete(self, *, tag, system, user, model=None, metadata=None):
                from orchestra.providers.base import Completion

                return Completion(text=ask_json(), model="stub", tokens_in=1, tokens_out=1)

        self.lead.provider = Provider()
        self.lead.config = SimpleNamespace(run_id="r1", model_lead="lead-model",
                                           queue_dir=str(self.queue), max_units=4)
        self.lead.remember = []
        self.lead.profile_update = {}
        self.lead._session_context = lambda: ""  # type: ignore[method-assign]
        self.lead._demo_modules = lambda task: []  # type: ignore[method-assign]
        self.lead._installed_mcp = lambda: []  # type: ignore[method-assign]
        self.lead._recall_block = lambda remembered: ""  # type: ignore[method-assign]
        self.lead._profile_block = lambda: ""  # type: ignore[method-assign]
        self.lead._runtime_context = lambda modules, installed: ""  # type: ignore[method-assign]
        answer = self.lead.plan()
        self.assertIsInstance(answer, str)
        self.assertIn("gmail.com", answer)
        # The request is the page service's, in the queue it reads.
        self.assertEqual(len(RequestStore(self.queue / "vault-requests").pending()), 1)

    def test_a_site_that_is_not_a_host_gets_the_repair_round(self) -> None:
        class Provider:
            name = "stub"

            def __init__(self) -> None:
                self.replies = [ask_json(site="my gmail password"), '{"reply": "Quel service ?"}']
                self.prompts: list[str] = []

            def complete(self, *, tag, system, user, model=None, metadata=None):
                from orchestra.providers.base import Completion

                self.prompts.append(user)
                return Completion(text=self.replies.pop(0), model="stub", tokens_in=1, tokens_out=1)

        provider = Provider()
        self.lead.provider = provider
        self.lead.config = SimpleNamespace(run_id="r1", model_lead="lead-model",
                                           queue_dir=str(self.queue), max_units=4)
        self.lead.remember = []
        self.lead.profile_update = {}
        self.lead._session_context = lambda: ""  # type: ignore[method-assign]
        self.lead._demo_modules = lambda task: []  # type: ignore[method-assign]
        self.lead._installed_mcp = lambda: []  # type: ignore[method-assign]
        self.lead._recall_block = lambda remembered: ""  # type: ignore[method-assign]
        self.lead._profile_block = lambda: ""  # type: ignore[method-assign]
        self.lead._runtime_context = lambda modules, installed: ""  # type: ignore[method-assign]
        self.assertEqual(self.lead.plan(), "Quel service ?")
        # The rejection carries the reason, so the second answer can fix it.
        self.assertIn("a site is a host", provider.prompts[1])


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
