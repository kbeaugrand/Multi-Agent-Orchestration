"""A run that could not finish answers in words a person can act on (#208).

Kevin's report: a blocked run answered `Run blocked. Unfinished units: - diagnostic-voies:
failed (timeout after 900s)`. The number names no setting, so the person can only guess. These
tests hold the three promises of the new answer: it says what happened, it names the setting
with the value in force and one to try, and it leaves the raw detail to the report.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestra import failures
from orchestra.agents.lead import Lead
from orchestra.config import Config
from orchestra.observability import render_report


def task(unit_id: str, status: str = "failed", error: str = "") -> SimpleNamespace:
    return SimpleNamespace(id=unit_id, status=status, last_error=error, attempts=1, verdict=None, deliverable="")


class ExplainTests(unittest.TestCase):
    def test_a_unit_timeout_names_the_setting_and_a_value_to_try(self) -> None:
        summary = failures.explain(
            status="blocked",
            tasks=[task("diagnostic-voies", error="timeout after 900s")],
            report="runs/r1/report.md",
            config={"ORCH_UNIT_TIMEOUT_S": 900},
        )
        reason = summary.reasons[0]
        self.assertEqual(reason.kind, "unit_timeout")
        self.assertEqual(reason.setting, "ORCH_UNIT_TIMEOUT_S")
        self.assertEqual((reason.current, reason.suggested), (900, 1800))
        sentence = reason.sentence()
        self.assertIn("ORCH_UNIT_TIMEOUT_S", sentence)
        self.assertIn("900", sentence)
        self.assertIn("1800", sentence)
        self.assertNotIn("timeout after", sentence)

    def test_units_that_hit_the_same_limit_are_one_reason(self) -> None:
        summary = failures.explain(
            status="blocked",
            tasks=[
                task("a", error="timeout after 900s"),
                task("b", error="timeout after 900s"),
                task("c", status="accepted"),
            ],
            config={"ORCH_UNIT_TIMEOUT_S": 900},
        )
        self.assertEqual(len(summary.reasons), 1)
        self.assertEqual(summary.reasons[0].units, ("a", "b"))
        self.assertEqual((summary.accepted, summary.total), (1, 3))
        self.assertIn("1 of 3", summary.headline)

    def test_a_dependency_failure_invents_no_setting(self) -> None:
        summary = failures.explain(
            status="blocked",
            tasks=[task("c", status="blocked", error="dependency failed")],
        )
        reason = summary.reasons[0]
        self.assertEqual(reason.kind, "dependency_failed")
        self.assertEqual(reason.setting, "")
        self.assertNotIn("`", reason.sentence())

    def test_an_unrecognised_error_keeps_what_the_unit_said(self) -> None:
        summary = failures.explain(
            status="failed",
            tasks=[task("a", error="verification refused: 2 checks failed")],
        )
        reason = summary.reasons[0]
        self.assertEqual(reason.kind, "failed")
        self.assertIn("2 checks failed", reason.sentence())

    def test_the_answer_reads_as_prose_and_points_at_the_report(self) -> None:
        summary = failures.explain(
            status="blocked",
            tasks=[task("diagnostic-voies", error="timeout after 900s")],
            report="runs/r1/report.md",
            config={"ORCH_UNIT_TIMEOUT_S": 900},
        )
        rendered = summary.render()
        self.assertIn("The run could not finish", rendered)
        self.assertIn("ORCH_UNIT_TIMEOUT_S", rendered)
        self.assertIn("runs/r1/report.md", rendered)
        self.assertIn("change the one above and ask again", rendered)
        self.assertNotIn("Unfinished units", rendered)

    def test_the_summary_is_json_ready_for_the_manifest(self) -> None:
        summary = failures.explain(
            status="blocked",
            tasks=[task("a", error="timeout after 900s")],
            report="runs/r1/report.md",
            config={"ORCH_UNIT_TIMEOUT_S": 900},
        )
        found = summary.as_dict()
        self.assertEqual(found["status"], "blocked")
        self.assertEqual(found["reasons"][0]["setting"], "ORCH_UNIT_TIMEOUT_S")
        self.assertEqual(found["reasons"][0]["suggested"], 1800)
        self.assertEqual(found["report"], "runs/r1/report.md")

    def test_a_budget_message_names_its_own_limit(self) -> None:
        summary = failures.explain(
            status="failed",
            tasks=[task("a", error="wallclock budget exhausted (3600 / 3600)")],
            config={"ORCH_WALLCLOCK_BUDGET_S": 3600},
        )
        reason = summary.reasons[0]
        self.assertEqual(reason.kind, "wallclock")
        self.assertEqual((reason.setting, reason.current, reason.suggested), ("ORCH_WALLCLOCK_BUDGET_S", 3600, 7200))

    def test_a_unit_the_run_never_reached_is_not_a_failure(self) -> None:
        summary = failures.explain(status="blocked", tasks=[task("later", status="pending", error="")])
        reason = summary.reasons[0]
        self.assertEqual(reason.kind, "not_started")
        self.assertIn("never started", reason.sentence())
        self.assertEqual(reason.setting, "")

    def test_a_finished_run_has_nothing_to_explain(self) -> None:
        summary = failures.explain(status="accepted", tasks=[task("a", status="accepted")])
        self.assertEqual(summary.reasons, ())


class AnswerTests(unittest.TestCase):
    """The lead's answer itself, which is what the person reads in the console."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        (self.workspace / "runs" / "r1").mkdir(parents=True)
        self.lead = Lead.__new__(Lead)
        self.lead.registry = mock.Mock()
        self.lead.log = mock.Mock()
        self.lead.run_dir = "runs/r1"
        self.lead.failure = None
        config = Config.__new__(Config)
        for name, value in (
            ("workspace", self.workspace),
            ("run_id", "r1"),
            ("unit_timeout_s", 900),
            ("wallclock_budget_s", 3600),
            ("token_budget", 1_000_000),
        ):
            object.__setattr__(config, name, value)
        self.lead.config = config

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_timed_out_run_answers_with_the_setting_not_the_seconds(self) -> None:
        self.lead.registry.all_tasks.return_value = [task("diagnostic-voies", error="timeout after 900s")]
        answer = self.lead._answer("blocked", [])  # noqa: SLF001 - the answer is the assertion
        self.assertIn("ORCH_UNIT_TIMEOUT_S", answer)
        self.assertIn("runs/r1/report.md", answer)
        self.assertNotIn("Unfinished units", answer)
        self.assertEqual(self.lead.failure.status, "blocked")

    def test_the_report_keeps_the_same_reasons(self) -> None:
        failure = failures.explain(
            status="blocked",
            tasks=[task("a", error="timeout after 900s")],
            config={"ORCH_UNIT_TIMEOUT_S": 900},
        ).as_dict()
        report = render_report(
            run_id="r1",
            task="audit",
            status="blocked",
            plan_markdown="| unit |",
            tasks=[{"id": "a", "status": "failed", "attempts": 1, "deliverable": "x"}],
            verdicts=[],
            metrics={},
            skill=None,
            failure=failure,
        )
        self.assertIn("## Why the run stopped", report)
        self.assertIn("ORCH_UNIT_TIMEOUT_S", report)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
