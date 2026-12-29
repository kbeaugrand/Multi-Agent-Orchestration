"""The lead asks instead of guessing.

A plan that rests on a fact nobody gave is the expensive kind of wrong: the run looks
healthy, the units pass their own acceptance criteria, and the answer is about the wrong
thing. The console could already ask and answer (`console_link`); what was missing was
the lead using it. These tests pin the four outcomes - answered, nobody there, no answer,
asked twice - and that none of them stops a run.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestra.agents.lead import Lead, plan_after_question
from orchestra.contracts import LeadQuestion, extract_question
from orchestra.registry import Registry

UNIT = {
    "id": "audit-mod_01",
    "objective": "Audit mod_01_config.py against the six static rules and report every defect.",
    "deliverable": "runs/r1/artifacts/findings/mod_01.json",
    "acceptance": ["every finding names a rule and a line that exists"],
    "allowed_tools": ["inputs.read", "audit.scan"],
    "out_of_scope": ["editing the audited module"],
}
PLAN = json.dumps({"units": [UNIT]})
QUESTION = json.dumps({"question": {"text": "which repository should I audit?", "choices": ["sample_repo"]}})


class _Provider:
    """Answers with the replies it was given, and keeps what it was asked."""

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []

    def complete(self, *, tag: str, system: str, user: str, model: str, metadata: object = None):  # noqa: ANN001, ARG002
        self.prompts.append(user)
        text = self.replies.pop(0) if self.replies else PLAN
        return SimpleNamespace(text=text, model=model, tokens_in=1, tokens_out=1)


class _Responder:
    def __init__(self, reply: dict | None) -> None:
        self.reply = reply
        self.expected: list[str] = []

    def expect(self, request_id: str) -> None:
        self.expected.append(request_id)

    def wait(self, request_id: str, timeout: float | None) -> dict | None:  # noqa: ARG002
        return self.reply

    def forget(self, request_id: str) -> None:
        self.expected = [item for item in self.expected if item != request_id]


class _Console:
    def __init__(self, attached: bool = True) -> None:
        self.session = object() if attached else None
        self.sent: list[dict] = []

    def notify(self, message: dict) -> bool:
        if self.session is None:
            return False
        self.sent.append(message)
        return True


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        (root / "workspace" / "runs" / "r1").mkdir(parents=True)
        self.registry = Registry(root / "workspace" / "runs" / "r1" / "registry.sqlite", "r1")
        self.lead = Lead.__new__(Lead)
        self.lead.task = "audit the sample repository"
        self.lead.registry = self.registry
        self.lead.log = mock.Mock()
        self.lead.catalog = mock.Mock()
        self.lead.budget = mock.Mock()
        self.lead.sandbox = mock.Mock()
        self.lead.sandbox.listdir.return_value = ["mod_01_config.py"]
        self.lead.run_dir = "runs/r1"
        self.lead.console = None
        self.lead.responder = None
        config = SimpleNamespace(
            max_units=4,
            max_workers=2,
            run_id="r1",
            model_lead="lead-model",
            console_timeout_s=2,
            mcp_dir=None,
            mcp_index=None,
        )
        self.lead.config = config

    def tearDown(self) -> None:
        self.registry.close()
        self._tmp.cleanup()

    def _events(self, kind: str) -> list[dict]:
        rows = self.registry._conn.execute(  # noqa: SLF001 - reading the log is the assertion
            "SELECT payload FROM events WHERE kind=? ORDER BY seq", (kind,)
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def _attach(self, reply: dict | None, *, attached: bool = True) -> _Console:
        console = _Console(attached)
        self.lead.console = console
        self.lead.responder = _Responder(reply)
        return console


class ExtractQuestionTest(unittest.TestCase):
    def test_a_plan_is_not_a_question(self) -> None:
        self.assertIsNone(extract_question(PLAN))

    def test_a_question_is_read_with_its_choices(self) -> None:
        question = extract_question(QUESTION)
        assert question is not None
        self.assertEqual(question.text, "which repository should I audit?")
        self.assertEqual(question.choices, ("sample_repo",))

    def test_a_bare_string_is_a_question(self) -> None:
        question = extract_question(json.dumps({"question": "which one?"}))
        assert question is not None
        self.assertEqual(question.text, "which one?")
        self.assertEqual(question.choices, ())

    def test_prose_is_left_to_the_plan_parser(self) -> None:
        self.assertIsNone(extract_question("I would like to know more"))


class AskTest(_Base):
    def test_the_answer_is_recorded_and_used_to_replan(self) -> None:
        self._attach({"type": "answer", "id": "lead-question-1", "text": "the sample_repo"})
        provider = _Provider(QUESTION, PLAN)
        self.lead.provider = provider

        plan = self.lead.plan()

        self.assertEqual([contract.id for contract in plan], ["audit-mod_01"])
        self.assertEqual(len(provider.prompts), 2)
        self.assertIn("which repository should I audit?", provider.prompts[1])
        self.assertIn("the sample_repo", provider.prompts[1])
        record = self._events("lead_question")[0]
        self.assertEqual(record["outcome"], "answered")
        self.assertEqual(record["answer"], "the sample_repo")

    def test_the_question_reaches_the_console_as_an_ask(self) -> None:
        console = self._attach({"type": "answer", "id": "lead-question-1", "text": "yes"})
        self.lead.provider = _Provider(QUESTION, PLAN)

        self.lead.plan()

        self.assertEqual(console.sent[0]["type"], "ask")
        self.assertEqual(console.sent[0]["text"], "which repository should I audit?")
        self.assertEqual(console.sent[0]["choices"], ["sample_repo"])

    def test_without_a_console_the_run_carries_on(self) -> None:
        provider = _Provider(QUESTION, PLAN)
        self.lead.provider = provider

        plan = self.lead.plan()

        self.assertEqual([contract.id for contract in plan], ["audit-mod_01"])
        self.assertEqual(self._events("lead_question")[0]["outcome"], "no-console")
        self.assertIn("Do not ask again", provider.prompts[1])

    def test_no_answer_is_a_timeout_and_not_a_stop(self) -> None:
        self._attach(None)
        provider = _Provider(QUESTION, PLAN)
        self.lead.provider = provider

        plan = self.lead.plan()

        self.assertEqual(len(plan), 1)
        self.assertEqual(self._events("lead_question")[0]["outcome"], "timeout")
        self.assertIn("Nobody answered", provider.prompts[1])

    def test_a_second_question_is_not_asked(self) -> None:
        console = self._attach({"type": "answer", "id": "lead-question-1", "text": "the sample_repo"})
        self.lead.provider = _Provider(QUESTION, QUESTION, PLAN)

        plan = self.lead.plan()

        # Asked once, then the reply was used as a plan, rejected, and repaired.
        self.assertEqual([item["type"] for item in console.sent], ["ask"])
        self.assertEqual(self._events("lead_question")[-1]["outcome"], "asked-again")
        self.assertEqual(len(plan), 1)

    def test_the_repair_prompt_keeps_the_answer(self) -> None:
        self._attach({"type": "answer", "id": "lead-question-1", "text": "the sample_repo"})
        provider = _Provider(QUESTION, "not a plan at all", PLAN)
        self.lead.provider = provider

        plan = self.lead.plan()

        self.assertEqual(len(plan), 1)
        self.assertIn("the sample_repo", provider.prompts[-1])


class ReplanPromptTest(unittest.TestCase):
    def test_no_answer_tells_the_model_to_plan_anyway(self) -> None:
        prompt = plan_after_question("task", LeadQuestion("which one?"), None)
        self.assertIn("Nobody answered", prompt)
        self.assertIn("Do not ask again", prompt)

    def test_an_answer_is_carried_into_the_prompt(self) -> None:
        prompt = plan_after_question("task", LeadQuestion("which one?"), "the second")
        self.assertIn("the second", prompt)
        self.assertIn("Do not ask another question", prompt)


if __name__ == "__main__":
    unittest.main()
