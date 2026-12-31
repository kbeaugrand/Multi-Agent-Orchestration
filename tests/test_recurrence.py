"""A question asked again and again, or an instruction given once, becomes a proposal (#235).

The owner asked for the second half of the issue in his own words: "transforme ces instructions en
skills de temps en temps". What is asserted here: the same question written two ways is one
signature, a question that comes back enough times is proposed once (and not twice), an
instruction the person gives once is proposed without waiting for a repeat, nothing is published
by this path, and a proposal carries a procedure rather than a transcript.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestra import recurrence, skill_job
from orchestra.agents import skill_writer
from orchestra.agents.lead import Lead
from orchestra.catalog import Exchange, open_catalog
from orchestra.config import Config
from orchestra.providers.base import Completion
from orchestra.registry import Registry


def exchange(
    seq: int,
    question: str,
    answer: str,
    *,
    kind: str = "reply",
    ts: str = "2026-12-31T10:00:00+00:00",
) -> Exchange:
    return Exchange(
        seq=seq, session_id="r1", ts=ts, actor="lead", kind=kind, model="stub",
        prompt="", response="", data={
            "question": question, "answer": answer, "signature": recurrence.signature(question),
        },
        tokens_in=0, tokens_out=0, prev_hash="", hash="",
    )


class SignatureTest(unittest.TestCase):
    def test_the_same_question_asked_politely_or_bluntly_is_one_signature(self) -> None:
        polite = "Peux-tu me donner un lien pour stocker mon mot de passe Gmail ?"
        blunt = "donne moi un lien pour stocker mon mot de passe gmail"
        self.assertEqual(recurrence.signature(polite), recurrence.signature(blunt))

    def test_different_questions_keep_different_signatures(self) -> None:
        self.assertNotEqual(
            recurrence.signature("quel temps fait-il"), recurrence.signature("où est la gare")
        )


class InstructionTest(unittest.TestCase):
    def test_an_instruction_is_recognised_in_both_languages(self) -> None:
        for message in (
            "Quand je demande un lien de coffre, fais-le tout de suite",
            "Désormais, quand je demande un lien, utilise la page du coffre",
            "From now on, when I ask for a link, give me the vault page",
            "Retiens que je veux toujours un lien",
        ):
            with self.subTest(message=message):
                self.assertTrue(recurrence.is_instruction(message))

    def test_a_question_is_not_an_instruction(self) -> None:
        for message in ("Quel temps fait-il ?", "donne-moi un lien pour stocker mon mot de passe"):
            with self.subTest(message=message):
                self.assertFalse(recurrence.is_instruction(message))


class RepeatsTest(unittest.TestCase):
    def test_a_question_that_came_back_reaches_the_threshold(self) -> None:
        rows = [
            exchange(1, "donne-moi un lien pour stocker mon mot de passe gmail", "Voici le lien 1"),
            exchange(2, "Peux-tu me donner un lien pour stocker mon mot de passe Gmail ?", "Voici le lien 2"),
            exchange(3, "donne moi un lien pour stocker mon mot de passe gmail", "Voici le lien 3"),
        ]
        found = recurrence.repeats(rows, minimum=3)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].occurrences, 3)
        self.assertEqual(len(found[0].answers), 3)
        evidence = found[0].evidence()
        self.assertEqual(evidence["source"], "repeated_answer")
        self.assertEqual(evidence["task_kind"], "directive")
        # The evidence carries the question, not the whole conversation.
        self.assertEqual(evidence["task"], "donne moi un lien pour stocker mon mot de passe gmail")

    def test_two_occurrences_are_not_a_procedure(self) -> None:
        rows = [
            exchange(1, "donne-moi un lien gmail", "a"),
            exchange(2, "donne-moi un lien gmail", "b"),
        ]
        self.assertEqual(recurrence.repeats(rows, minimum=3), [])

    def test_a_plan_exchange_is_not_a_direct_answer(self) -> None:
        rows = [exchange(index, "même question", "x", kind="plan") for index in range(1, 5)]
        self.assertEqual(recurrence.repeats(rows, minimum=3), [])

    def test_the_window_drops_what_is_too_old(self) -> None:
        rows = [
            exchange(1, "donne-moi un lien", "a", ts="2026-01-01T10:00:00+00:00"),
            exchange(2, "donne-moi un lien", "b", ts="2026-12-30T10:00:00+00:00"),
        ]
        kept = recurrence.within_window(rows, days=30, now="2026-12-31T10:00:00+00:00")
        self.assertEqual([row.seq for row in kept], [2])


class ProposalGateTest(unittest.TestCase):
    """The gate is the same one a run's proposal passes, with the proof a directive has."""

    def markdown(self, evidence_line: str) -> str:
        return (
            "---\nname: vault-link-on-request\n"
            "description: Use when the person asks for a link to store a credential\n---\n\n"
            "## Procedure\n\n1. Ask for the request with the site as a host.\n"
            "2. Answer with the link, the site and the fields.\n\n"
            f"## Evidence\n\n{evidence_line}\n"
        )

    def test_a_directive_proved_by_the_question_passes(self) -> None:
        signature = recurrence.signature("donne-moi un lien pour stocker mon mot de passe gmail")
        evidence = {"source": "repeated_answer", "signature": signature, "task": "donne-moi un lien"}
        self.assertEqual(skill_writer._proposal_reason(self.markdown(signature), evidence), "")  # noqa: SLF001

    def test_a_directive_that_does_not_name_its_question_is_refused(self) -> None:
        evidence = {"source": "repeated_answer", "signature": "un lien de coffre", "task": "x"}
        reason = skill_writer._proposal_reason(self.markdown("some other question"), evidence)  # noqa: SLF001
        self.assertIn("does not name the question", reason)

    def test_a_run_proposal_still_needs_its_run_and_unit(self) -> None:
        evidence = {"run_id": "r1", "units": ["facts"]}
        reason = skill_writer._proposal_reason(self.markdown("nothing here"), evidence)  # noqa: SLF001
        self.assertIn("does not name the run", reason)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        (self.workspace / "runs" / "r1").mkdir(parents=True)
        self.registry = Registry(self.workspace / "runs" / "r1" / "registry.sqlite", "r1")
        self.lead = Lead.__new__(Lead)
        self.lead.task = "donne-moi un lien pour stocker mon mot de passe gmail"
        self.lead.registry = self.registry
        self.lead.log = mock.Mock()
        self.lead.catalog = mock.MagicMock()
        self.lead.catalog.exchanges.return_value = []
        self.lead.budget = mock.Mock()
        self.lead.console = None
        self.lead.run_dir = "runs/r1"
        self.lead.skill_job = None
        self.lead.config = SimpleNamespace(
            run_id="r1", model_lead="lead-model", workspace=self.workspace,
            queue_dir=str(root / "queue"), run_dir=self.workspace / "runs" / "r1",
        )

    def tearDown(self) -> None:
        self.registry.close()
        self._tmp.cleanup()

    def proposals(self) -> list[dict]:
        """The `skill_proposal` rows the lead appended to the catalogue."""
        return [
            call.kwargs["data"]
            for call in self.lead.catalog.append.call_args_list
            if call.kwargs.get("kind") == "skill_proposal"
        ]


class ProposeTest(_Base):
    def test_a_repeated_question_is_proposed_once(self) -> None:
        rows = [
            exchange(1, "donne-moi un lien pour stocker mon mot de passe gmail", "Voici le lien 1"),
            exchange(2, "Peux-tu me donner un lien pour stocker mon mot de passe Gmail ?", "Voici le lien 2"),
            exchange(3, "donne moi un lien pour stocker mon mot de passe gmail", "Voici le lien 3"),
        ]
        self.lead.catalog.exchanges.return_value = rows
        with mock.patch("orchestra.skill_job.enqueue", return_value="req-1") as enqueue:
            self.lead._propose_recurring()  # noqa: SLF001
        self.assertEqual(enqueue.call_count, 1)
        evidence = enqueue.call_args.args[1]
        self.assertEqual(evidence["source"], "repeated_answer")
        self.assertEqual(evidence["task_kind"], "directive")
        self.assertEqual(self.proposals()[0]["status"], "queued")
        self.assertEqual(self.lead.skill_job["at"], "repeated_answer")

    def test_a_second_identical_question_does_not_propose_again(self) -> None:
        already = exchange(4, "donne-moi un lien gmail", "", kind="skill_proposal")
        object.__setattr__(already, "data", {"signature": recurrence.signature("donne-moi un lien gmail")})
        rows = [
            exchange(1, "donne-moi un lien gmail", "a"),
            exchange(2, "donne-moi un lien gmail", "b"),
            exchange(3, "donne-moi un lien gmail", "c"),
            already,
        ]
        self.lead.catalog.exchanges.return_value = rows
        with mock.patch("orchestra.skill_job.enqueue", return_value="req-1") as enqueue:
            self.lead._propose_recurring()  # noqa: SLF001
        self.assertEqual(enqueue.call_count, 0)

    def test_an_instruction_given_once_is_proposed(self) -> None:
        self.lead.task = "Quand je demande un lien de coffre, fais-le tout de suite"
        with mock.patch("orchestra.skill_job.enqueue", return_value="req-2") as enqueue:
            self.lead._propose_recurring()  # noqa: SLF001
        self.assertEqual(enqueue.call_count, 1)
        evidence = enqueue.call_args.args[1]
        self.assertEqual(evidence["source"], "standing_instruction")
        self.assertEqual(evidence["occurrences"], 1)

    def test_no_container_runtime_is_a_named_record_not_a_crash(self) -> None:
        from orchestra.skill_job import SkillJobError

        self.lead.task = "Quand je demande un lien, fais-le tout de suite"
        with mock.patch("orchestra.skill_job.enqueue", side_effect=SkillJobError("no queue")):
            self.lead._propose_recurring()  # noqa: SLF001
        self.assertEqual(self.proposals()[0]["status"], "not queued")
        self.assertIn("no queue", self.proposals()[0]["reason"])

    def test_one_run_asks_for_one_proposal_and_leaves_the_rest_owed(self) -> None:
        self.lead.task = "Quand je demande un lien de coffre, fais-le tout de suite"
        self.lead.catalog.exchanges.return_value = [
            exchange(seq, "quel est le statut du build", "vert") for seq in range(1, 4)
        ]
        with mock.patch("orchestra.skill_job.enqueue", return_value="req-3") as enqueue:
            self.lead._propose_recurring()  # noqa: SLF001
        self.assertEqual(enqueue.call_count, 1)
        self.assertEqual([row["source"] for row in self.proposals()], ["standing_instruction"])

    def test_a_proposal_that_never_reached_the_queue_is_still_owed(self) -> None:
        row = exchange(1, "x", "", kind="skill_proposal")
        object.__setattr__(row, "data", {"signature": "lien coffre", "status": "not queued"})
        self.assertEqual(recurrence.proposed_signatures([row]), set())

    def test_an_ordinary_question_proposes_nothing(self) -> None:
        self.lead.task = "Quel temps fait-il ?"
        with mock.patch("orchestra.skill_job.enqueue") as enqueue:
            self.lead._propose_recurring()  # noqa: SLF001
        self.assertEqual(enqueue.call_count, 0)


class JobTest(unittest.TestCase):
    """The real enqueue and process steps, with only the model replaced."""

    def test_a_directive_goes_through_the_job_and_the_gate_and_is_registered(self) -> None:
        evidence = recurrence.instruction_evidence("Quand je demande un lien de coffre, fais-le tout de suite")
        markdown = (
            "---\nname: vault-link-on-request\n"
            "description: Use when the person asks for a link to store a credential\n"
            "task_kind: directive\n---\n\n# Vault link\n\n## Procedure\n\n"
            "1. Ask for the credential request with the site as a host.\n"
            "2. Answer with the link, the site and the field names, never a value.\n\n"
            f"## Evidence\n\n- from: {evidence['signature']}\n"
        )

        class Provider:
            name = "stub"

            def complete(self, *, tag, system, user, model=None, metadata=None):
                assert "## A directive" in system
                return Completion(text=markdown, model="stub", tokens_in=1, tokens_out=1)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data").mkdir()
            variables = {
                "ORCH_PROVIDER": "mock",
                "ORCH_WORKSPACE": str(root / "workspace"),
                "ORCH_INPUTS": str(root / "data"),
                "ORCH_QUEUE_DIR": str(root / "queue"),
                "ORCH_RUN_ID": "run-directive-1",
                "ORCH_LOG_LEVEL": "error",
            }
            with mock.patch.dict(os.environ, variables, clear=True):
                config = Config.from_env()
                config.run_dir.mkdir(parents=True)
                Registry(config.run_dir / "registry.sqlite", config.run_id).close()
                skill_job.enqueue(config, evidence)
                with mock.patch("orchestra.agents.lead.build_provider", return_value=Provider()):
                    ok, reason, name = skill_job.process(config, config.run_dir / skill_job.JOB_FILE)
                catalog = open_catalog(config.workspace)
                try:
                    rows = [row for row in catalog.skills() if row["name"] == "vault-link-on-request"]
                finally:
                    catalog.close()
        self.assertTrue(ok, reason)
        self.assertEqual(name, "vault-link-on-request", reason)
        self.assertEqual([(row["gate"], row["task_kind"]) for row in rows], [("passed", "directive")])


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
