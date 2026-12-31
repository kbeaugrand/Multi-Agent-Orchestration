"""The lead looks in the skills before it answers a person, not only before it plans (#235).

The owner asked the chat for a link to store his Gmail password and got advice about password
managers, because the procedure existed and the direct-answer path never consulted it. What is
asserted here: a match above the threshold answers from the procedure and names it, a miss and an
unavailable index leave the answer as it was, and a reply that already comes from a procedure is
not handed back to a model that would paraphrase it.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestra.agents.lead import Lead
from orchestra.providers.base import Completion, ProviderError
from orchestra.registry import Registry

PROCEDURE = """# Storing a credential

When the person asks for a link to store a credential, answer with the link the vault page
serves, the site and the field names. Never ask for the secret in the chat.
"""


class _Index:
    """The skill side of the vector store, answering what the test wants it to."""

    def __init__(self, match=None, why: str = "", available: bool = True) -> None:
        self.match = match
        self.why = why
        self.available = available
        self.asked: list[str] = []

    def best(self, task: str):
        self.asked.append(task)
        return self.match, self.why


class _Provider:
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
        return Completion(text=text, model=model or "stub", tokens_in=5, tokens_out=5)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        (self.workspace / "runs" / "r1").mkdir(parents=True)
        (self.workspace / "skills" / "storing-a-credential").mkdir(parents=True)
        (self.workspace / "skills" / "storing-a-credential" / "SKILL.md").write_text(
            PROCEDURE, encoding="utf-8"
        )
        self.registry = Registry(self.workspace / "runs" / "r1" / "registry.sqlite", "r1")
        self.lead = Lead.__new__(Lead)
        self.lead.task = "donne-moi un lien pour stocker mon mot de passe gmail"
        self.lead.registry = self.registry
        self.lead.log = mock.Mock()
        self.lead.catalog = mock.MagicMock()
        self.lead.catalog.skills.return_value = [
            {"name": "storing-a-credential", "version": 2, "gate": "passed",
             "path": "skills/storing-a-credential"}
        ]
        self.lead.budget = mock.Mock()
        self.lead.console = None
        self.lead.run_dir = "runs/r1"
        self.lead.config = SimpleNamespace(run_id="r1", model_lead="lead-model",
                                           workspace=self.workspace, skill_match_min=0.35)
        self.lead.provider = _Provider("Voici le lien pour enregistrer l'identifiant gmail.com.")
        self.index = _Index()
        self.lead._skill_index = lambda: self.index  # type: ignore[method-assign]

    def tearDown(self) -> None:
        self.registry.close()
        self._tmp.cleanup()

    def searches(self) -> list[dict]:
        return [row["payload"] for row in self.registry.events() if row["kind"] == "skill_search"]


class ConsultTest(_Base):
    def test_a_match_answers_from_the_procedure_and_names_it(self) -> None:
        self.index.match = SimpleNamespace(name="storing-a-credential", version=2, score=0.82)
        reply = self.lead._answer_with_skills("Je ne peux pas vous aider avec ça.")  # noqa: SLF001
        self.assertIn("Voici le lien", reply)
        self.assertIn("procedure: storing-a-credential v2", reply)
        # The procedure itself was in front of the model, so the answer follows it.
        self.assertIn("Storing a credential", self.lead.provider.prompts[0])
        self.assertEqual(self.lead.provider.tags, ["answer_skill"])
        self.assertEqual(self.searches()[0]["phase"], "answer")
        self.assertEqual(self.searches()[0]["matched"], "storing-a-credential")
        self.assertEqual(self.searches()[0]["score"], 0.82)

    def test_the_query_is_the_persons_own_words(self) -> None:
        self.lead._answer_with_skills("peu importe")  # noqa: SLF001
        self.assertEqual(self.index.asked, [self.lead.task])

    def test_no_match_leaves_the_answer_as_it_was(self) -> None:
        reply = self.lead._answer_with_skills("Une réponse directe.")  # noqa: SLF001
        self.assertEqual(reply, "Une réponse directe.")
        self.assertEqual(self.lead.provider.tags, [])
        self.assertEqual(self.searches()[0]["matched"], "")
        self.assertEqual(self.searches()[0]["phase"], "answer")

    def test_an_unavailable_index_answers_as_today_and_says_it_was_not_queried(self) -> None:
        self.index.available = False
        self.index.why = "the skill index is not reachable"
        reply = self.lead._answer_with_skills("Une réponse directe.")  # noqa: SLF001
        self.assertEqual(reply, "Une réponse directe.")
        self.assertFalse(self.searches()[0]["queried"])
        self.assertEqual(self.searches()[0]["matched"], "")

    def test_a_match_the_catalogue_no_longer_holds_is_not_used(self) -> None:
        self.index.match = SimpleNamespace(name="retired-skill", version=1, score=0.9)
        reply = self.lead._answer_with_skills("Une réponse directe.")  # noqa: SLF001
        self.assertEqual(reply, "Une réponse directe.")
        self.assertIn("still holds", self.searches()[0]["reason"])

    def test_a_reply_that_already_follows_a_procedure_is_not_paraphrased(self) -> None:
        self.index.match = SimpleNamespace(name="storing-a-credential", version=2, score=0.9)
        self.lead._answer_is_procedural = True
        link_reply = "Voici le lien : http://127.0.0.1:8099/r/abc"
        self.assertEqual(self.lead._answer_with_skills(link_reply), link_reply)  # noqa: SLF001
        self.assertEqual(self.lead.provider.tags, [])
        self.assertEqual(self.searches()[0]["reason"], "the reply already follows it")

    def test_a_model_that_cannot_answer_leaves_the_reply_alone(self) -> None:
        self.index.match = SimpleNamespace(name="storing-a-credential", version=2, score=0.9)
        self.lead.provider = _Provider(ProviderError("the model is down"))
        self.assertEqual(self.lead._answer_with_skills("Une réponse."), "Une réponse.")  # noqa: SLF001

    def test_an_unreadable_procedure_leaves_the_reply_alone(self) -> None:
        self.index.match = SimpleNamespace(name="storing-a-credential", version=2, score=0.9)
        self.lead.catalog.skills.return_value = [
            {"name": "storing-a-credential", "version": 2, "gate": "passed", "path": "skills/gone"}
        ]
        self.assertEqual(self.lead._answer_with_skills("Une réponse."), "Une réponse.")  # noqa: SLF001
        self.assertEqual(self.lead.provider.tags, [])


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
