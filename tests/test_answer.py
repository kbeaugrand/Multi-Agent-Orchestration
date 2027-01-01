"""The answer is for the person, and it is checked before it is shown (#238).

Two things are asserted here. The check itself: what it refuses, what it lets through, and the
fact that it is a function over the text rather than a second model. And the lead's use of it: an
answer that is refused is asked for once more with the reason, the refusal is recorded, and a
model that cannot answer leaves the units' work as the answer rather than an empty screen.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestra import answer
from orchestra.agents.lead import Lead
from orchestra.providers.base import Completion, ProviderError
from orchestra.registry import Registry

FRENCH_QUESTION = "Peux-tu me dire ce que contient le fichier de configuration ?"
FRENCH_ANSWER = (
    "Le fichier contient trois règles, et c'est la deuxième qui refuse la requête : elle exige "
    "un jeton que le service n'envoie pas. Le reste du fichier est du bruit."
)
ENGLISH_ANSWER = (
    "The file holds three rules, and the second one refuses the request because it wants a token "
    "the service never sends. The rest of the file is noise."
)


class LanguageTest(unittest.TestCase):
    def test_french_and_english_are_told_apart(self) -> None:
        self.assertEqual(answer.language(FRENCH_QUESTION), "fr")
        self.assertEqual(answer.language(ENGLISH_ANSWER), "en")

    def test_a_text_with_too_little_to_go_on_claims_nothing(self) -> None:
        # An empty answer is honest: refusing on a language the check could not identify would
        # make the check the problem.
        self.assertEqual(answer.language("R005"), "")
        self.assertEqual(answer.language(""), "")


class SimilarityTest(unittest.TestCase):
    def test_a_copied_report_is_recognised(self) -> None:
        report = "The audit found twelve findings across six modules. " * 4
        self.assertGreaterEqual(answer.similarity(report, report), 0.99)

    def test_a_reply_that_quotes_one_line_is_not_a_copy(self) -> None:
        report = "The audit found twelve findings across six modules. " * 4
        reply = (
            "Twelve findings across six modules, four of them blocking. The first is a hardcoded "
            "credential in the configuration loader, which is why the run stopped there. Fixing "
            "that one first is what unblocks the other three."
        )
        self.assertLess(answer.similarity(reply, report), answer.COPY_THRESHOLD)


class JudgeTest(unittest.TestCase):
    def test_a_reply_for_the_person_passes(self) -> None:
        verdict = answer.judge(FRENCH_ANSWER, question=FRENCH_QUESTION)
        self.assertTrue(verdict.ok, verdict.reasons)

    def test_an_empty_answer_is_refused(self) -> None:
        verdict = answer.judge("   ", question=FRENCH_QUESTION)
        self.assertFalse(verdict.ok)
        self.assertIn("empty", verdict.reasons[0])

    def test_a_status_line_is_not_an_answer(self) -> None:
        for text in ("done", "3 units accepted", "Report: runs/r1/report.md"):
            with self.subTest(text=text):
                self.assertFalse(answer.judge(text, question=FRENCH_QUESTION).ok)

    def test_a_verbatim_copy_of_a_unit_report_is_refused_and_names_the_unit(self) -> None:
        report = (
            "| severity | count |\n| --- | --- |\n| blocking | 4 |\n\n"
            "mod_01_config.py line 19: a credential-looking literal is hardcoded in the source."
        )
        verdict = answer.judge(
            report, question="Que dit le rapport ?", sources=[("facts", report)]
        )
        self.assertFalse(verdict.ok)
        self.assertIn("copied", " ".join(verdict.reasons))
        self.assertIn("facts", " ".join(verdict.reasons))

    def test_an_answer_in_the_wrong_language_is_refused(self) -> None:
        verdict = answer.judge(ENGLISH_ANSWER, question=FRENCH_QUESTION)
        self.assertFalse(verdict.ok)
        self.assertIn("the question is in fr and the answer is in en", verdict.reasons)

    def test_an_answer_that_names_what_the_run_did_not_produce_is_refused(self) -> None:
        verdict = answer.judge(
            FRENCH_ANSWER + " Le détail est dans runs/r1/artifacts/nowhere.md.",
            question=FRENCH_QUESTION,
            known_paths={"runs/r1/report.md"},
        )
        self.assertFalse(verdict.ok)
        self.assertIn("runs/r1/artifacts/nowhere.md", " ".join(verdict.reasons))

    def test_a_path_the_run_produced_is_not_a_claim(self) -> None:
        verdict = answer.judge(
            FRENCH_ANSWER + " Le rapport complet est dans runs/r1/report.md.",
            question=FRENCH_QUESTION,
            known_paths={"runs/r1/report.md"},
        )
        self.assertTrue(verdict.ok, verdict.reasons)

    def test_the_verdict_is_recordable(self) -> None:
        verdict = answer.judge("done")
        self.assertEqual(verdict.as_dict()["ok"], False)
        self.assertTrue(verdict.line().startswith("the answer was refused"))


class _Provider:
    """A provider that answers with the texts it was given, in order."""

    name = "stub"

    def __init__(self, *texts: str | Exception) -> None:
        self.texts = list(texts)
        self.tags: list[str] = []
        self.prompts: list[str] = []

    def complete(self, *, tag: str, system: str, user: str, model=None, metadata=None) -> Completion:
        self.tags.append(tag)
        self.prompts.append(user)
        text = self.texts.pop(0)
        if isinstance(text, Exception):
            raise text
        return Completion(text=text, model=model or "stub", tokens_in=10, tokens_out=10)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        (root / "workspace" / "runs" / "r1").mkdir(parents=True)
        self.registry = Registry(root / "workspace" / "runs" / "r1" / "registry.sqlite", "r1")
        self.lead = Lead.__new__(Lead)
        self.lead.task = FRENCH_QUESTION
        self.lead.registry = self.registry
        self.lead.log = mock.Mock()
        self.lead.catalog = mock.MagicMock()
        self.lead.budget = mock.Mock()
        self.lead.console = None
        self.lead.run_dir = "runs/r1"
        self.lead.config = SimpleNamespace(run_id="r1", model_lead="lead-model")

    def tearDown(self) -> None:
        self.registry.close()
        self._tmp.cleanup()

    def judged(self) -> list[dict]:
        return [row for row in self.registry.events() if row["kind"] == "answer_judged"]

    def write(self, text: str | list[str | Exception]) -> str:
        """The lead's answer, with a provider that says what it is told to say."""
        self.lead.provider = _Provider(text) if isinstance(text, str) else _Provider(*text)
        return self.lead._for_the_person(  # noqa: SLF001
            "## facts\n\nthe material",
            question=FRENCH_QUESTION,
            limits="",
            deliverables={"facts": "the material"},
            known_paths={"runs/r1/report.md"},
        )


class LeadAnswerTest(_Base):
    def test_the_answer_is_the_leads_reply_not_the_units_text(self) -> None:
        self.assertEqual(self.write(FRENCH_ANSWER), FRENCH_ANSWER)

    def test_a_refused_answer_is_asked_again_with_the_reason(self) -> None:
        written = self.write(["done", FRENCH_ANSWER])
        self.assertEqual(written, FRENCH_ANSWER)
        provider = self.lead.provider
        self.assertEqual(provider.tags, ["answer", "answer_after_refusal"])
        # The second prompt carries the refusal, so the model is asked to fix that, not to guess.
        self.assertIn("A previous answer was refused", provider.prompts[1])
        self.assertIn("only reports a state", provider.prompts[1])
        judged = self.judged()
        self.assertEqual([row["payload"]["ok"] for row in judged], [False, True])
        self.assertEqual(judged[0]["payload"]["attempt"], 0)

    def test_two_refusals_keep_the_second_and_the_record_says_so(self) -> None:
        written = self.write(["done", "3 units accepted"])
        self.assertEqual(written, "3 units accepted")
        judged = self.judged()
        self.assertEqual(len(judged), 2)
        self.assertFalse(any(row["payload"]["ok"] for row in judged))

    def test_a_model_that_cannot_answer_leaves_the_material(self) -> None:
        written = self.write([ProviderError("the model is down")])
        self.assertIn("## facts", written)
        self.assertIn("the material", written)

    def test_the_catalog_records_both_attempts(self) -> None:
        self.write(["done", FRENCH_ANSWER])
        kinds = [call.kwargs["kind"] for call in self.lead.catalog.append.call_args_list]
        self.assertEqual(kinds, ["answer", "answer_after_refusal"])

    def test_a_copy_of_the_unit_text_is_refused_and_the_reason_names_it(self) -> None:
        unit_text = (
            "The audit found twelve findings across six modules, four of them blocking, and the "
            "first is a hardcoded credential in the configuration loader."
        )
        self.lead.provider = _Provider(unit_text, FRENCH_ANSWER)
        written = self.lead._for_the_person(  # noqa: SLF001
            unit_text, question=FRENCH_QUESTION, limits="",
            deliverables={"facts": unit_text}, known_paths={"runs/r1/report.md"},
        )
        self.assertEqual(written, FRENCH_ANSWER)
        self.assertIn("copied rather than answered", self.lead.provider.prompts[1])


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
