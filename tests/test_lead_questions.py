"""The lead asks instead of guessing.

A plan that rests on a fact nobody gave is the expensive kind of wrong: the run looks
healthy, the units pass their own acceptance criteria, and the answer is about the wrong
thing. The console could already ask and answer (`console_link`); what was missing was
the lead using it. These tests pin the four outcomes - answered, nobody there, no answer,
asked twice - and that none of them stops a run.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestra.agents.lead import Lead, plan_after_question
from orchestra.config import Config
from orchestra.contracts import ContractError, LeadQuestion, TaskContract, extract_question, parse_plan_or_reply
from orchestra.providers import MockProvider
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
        # A MagicMock because a model call is now a context manager (#157):
        # the catalog records the prompt in flight before the provider is asked.
        self.lead.catalog = mock.MagicMock()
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


class DirectReplyTest(unittest.TestCase):
    def test_greeting_finishes_without_a_worker_question_or_skill(self) -> None:
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(
            os.environ,
            {"ORCH_PROVIDER": "mock", "ORCH_WORKSPACE": root, "ORCH_INPUTS": root, "ORCH_RUN_ID": "chat-01"},
            clear=True,
        ):
            lead = Lead(Config.from_env(), "Bonjour")
            reply = "Bonjour ! Comment puis-je vous aider ?"
            provider = _Provider(json.dumps({"reply": reply}))
            console = mock.Mock()
            lead.console = console
            try:
                with mock.patch.object(lead, "provider", provider), mock.patch.object(lead, "_acquire_mcp") as acquire:
                    result = lead.execute()
                acquire.assert_not_called()
                self.assertEqual(len(provider.prompts), 1)
                console.notify.assert_called_once_with({"type": "say", "text": reply, "final": True})
                console.close.assert_called_once()
                self.assertEqual(result["reply"], reply)
                self.assertEqual(result["metrics"]["units_total"], 0)
                self.assertEqual(result["metrics"]["waves_count"], 0)
                self.assertIsNone(result["skill"])
                self.assertEqual((Path(root) / result["report"]).read_text(encoding="utf-8"), reply)
                self.assertEqual(lead.catalog.session("chat-01")["status"], "accepted")
            finally:
                lead.registry.close()
                lead.catalog.close()

    def test_empty_or_mixed_replies_cannot_bypass_validation(self) -> None:
        for data in ({"reply": " "}, {"reply": 42}, {"reply": "OK", "units": []}, {"reply": "OK", "question": "?"}):
            raw = json.dumps(data)
            with self.subTest(data=data):
                self.assertIsNone(extract_question(raw))
                with self.assertRaises(ContractError):
                    parse_plan_or_reply(raw)


class AskTest(_Base):
    def test_clarification_can_end_in_a_direct_answer(self) -> None:
        console = self._attach({"type": "answer", "text": "No audit, thanks."})
        self.lead.provider = _Provider(QUESTION, '{"reply":"Understood."}')
        self.assertEqual(self.lead.plan(), "Understood.")
        self.assertEqual([item["type"] for item in console.sent], ["ask"])

    def test_the_answer_is_recorded_and_used_to_replan(self) -> None:
        self.lead.task = "Audit the project."
        self._attach({"type": "answer", "id": "lead-question-1", "text": "the sample_repo"})
        provider = _Provider(QUESTION, PLAN)
        self.lead.provider = provider

        plan = self.lead.plan()

        assert not isinstance(plan, str)
        self.assertEqual([contract.id for contract in plan], ["audit-mod_01"])
        self.assertEqual(len(provider.prompts), 2)
        self.assertNotIn("- audit:", provider.prompts[0])
        self.assertIn("- audit:", provider.prompts[1])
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

        assert not isinstance(plan, str)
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


class RuntimeContextTest(_Base):
    def test_any_request_can_be_planned_and_demo_kinds_appear_only_with_the_demo(self) -> None:
        def listdir(rel: str, where: str) -> list[str]:  # noqa: ARG001
            if rel == ".":
                return ["notes.txt"]
            raise NotADirectoryError(rel)

        self.lead.sandbox.listdir.side_effect = listdir
        context = self.lead._runtime_context([], [])  # noqa: SLF001
        self.assertIn("- generic:", context)
        self.assertIn("Read-only inputs: notes.txt\n", context)
        self.assertIn("`inputs.read` args", context)
        self.assertNotIn("audit.scan", context)
        self.assertIn("- audit:", self.lead._runtime_context(["mod_01_config.py"], []))  # noqa: SLF001

    def test_the_demo_kinds_are_offered_only_to_a_request_that_names_the_demo(self) -> None:
        self.lead.sandbox.listdir.side_effect = lambda rel, where: {
            ".": ["sample_repo"],
            "sample_repo": ["mod_01_config.py"],
        }[rel]
        cases = {
            "tu sais faire quoi ?": False,
            "Bonjour, comment vas-tu ?": False,
            "Résume ce texte en trois points": False,
            "Summarise sample_report.txt": False,
            "audite sample_repo": True,
            "Audit the Python modules of data/sample_repo": True,
            "que fait mod_01_config.py ?": True,
            "quels modules violent R005 ?": True,
        }
        for task, offered in cases.items():
            with self.subTest(task=task):
                self.lead.task = task
                provider = _Provider('{"reply":"ok"}')
                self.lead.provider = provider
                self.lead.plan()
                self.assertEqual("- audit:" in provider.prompts[0], offered)
                self.assertEqual("sample_repo/mod_01_config.py" in provider.prompts[0], offered)

    def test_mentioning_a_file_is_not_an_order_to_audit_the_repository_offline(self) -> None:
        self.lead.provider = MockProvider()
        for task in ("Que fait mod_01_config.py ?", "Explique R005", "Liste les fichiers de sample_repo"):
            with self.subTest(task=task):
                self.lead.task = task
                plan = self.lead.plan()
                assert not isinstance(plan, str)
                self.assertEqual([unit.kind for unit in plan], ["generic"])

    def test_an_unsolicited_demo_plan_is_rejected_even_if_the_model_proposes_it(self) -> None:
        self.lead.task = "Bonjour"
        audit = json.dumps({"units": [{**UNIT, "kind": "audit", "payload": {"module": "mod_01_config.py"}}]})
        self.lead.provider = _Provider(audit, '{"reply":"Bonjour !"}')
        self.assertEqual(self.lead.plan(), "Bonjour !")


    def test_the_answer_names_the_layer_that_refused_a_web_call(self) -> None:
        self.lead.web = {
            "steps": [
                {"unit": "facts", "tool": "webactions", "target": "shop.example.com",
                 "layer": "answer", "fix": "open shop.example.com and read what it says"},
                {"unit": "facts", "tool": "fetch", "target": "api.example.com:443",
                 "layer": "allowlist", "fix": "add api.example.com to ORCH_WEB_ALLOWED_HOSTS"},
                {"unit": "facts", "tool": "fetch", "target": "ok.example.com:443"},
            ],
            "images": [],
            "error": "",
        }
        note = self.lead._web_refusal_note()  # noqa: SLF001
        # Outermost first, so the answer reads as the chain a person has to walk.
        self.assertLess(note.index("**allowlist**"), note.index("**answer**"))
        self.assertIn("api.example.com:443", note)
        self.assertIn("add api.example.com to ORCH_WEB_ALLOWED_HOSTS", note)
        self.assertIn("open shop.example.com and read what it says", note)
        self.assertNotIn("ok.example.com", note)

    def test_an_answer_with_no_web_refusal_adds_nothing(self) -> None:
        self.lead.web = {"steps": [{"tool": "webactions", "target": "ok.example.com"}],
                         "images": [], "error": ""}
        self.assertEqual(self.lead._web_refusal_note(), "")  # noqa: SLF001


class FinalAnswerTest(_Base):
    def test_the_answer_shows_the_accepted_result_and_names_what_failed(self) -> None:
        def unit(uid: str, depends_on: list[str]) -> dict:
            return {**UNIT, "id": uid, "deliverable": f"runs/r1/artifacts/{uid}.md", "depends_on": depends_on}

        plan = [TaskContract.from_dict(unit("facts", [])), TaskContract.from_dict(unit("summary", ["facts"])),
                TaskContract.from_dict(unit("extra", []))]
        for contract in plan:
            self.registry.add(contract.to_dict())
        self.registry.finish("facts", "accepted")
        self.registry.finish("summary", "accepted")
        self.registry.finish("extra", "failed", error="no final deliverable after 12 turns")
        self.lead.sandbox.read_text.side_effect = lambda path, where: f"text of {path}"

        answer = self.lead._answer("failed", plan)  # noqa: SLF001
        self.assertIn("## summary\n\ntext of runs/r1/artifacts/summary.md", answer)
        self.assertNotIn("text of runs/r1/artifacts/facts.md", answer)  # an intermediate result
        # A failure is answered in words a person can act on, not with the unit table (#208).
        self.assertIn("a unit failed (extra)", answer)
        self.assertIn("no final deliverable after 12 turns", answer)
        self.assertIn("runs/r1/report.md", answer)
        self.assertNotIn("Unfinished units", answer)


if __name__ == "__main__":
    unittest.main()
