"""A plan may ask for a skill of its own, and never waits on it forever (#195).

The proposal runs in its own container, so the plan cannot block on it: it asks, waits only
as long as the deployment allows (``ORCH_PLAN_SKILL_WAIT_S``, zero by default), and hands the
skill to the units that follow only if it is ready in time. What is asserted here is what a
person reads afterwards: which of the two happened, and that the plan went ahead either way.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestra import skill_job
from orchestra.agents.lead import Lead
from orchestra.contracts import TaskContract
from orchestra.observability import _skill_job_line, _skill_search_line


class RecordingRegistry:
    def __init__(self) -> None:
        self.rows: list[tuple[str, dict]] = []

    def log(self, kind, unit, payload=None):
        self.rows.append((kind, dict(payload or {})))

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.rows]


class QuietLog:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def emit(self, *args, **kwargs) -> None:
        self.lines.append(" ".join(str(arg) for arg in args))


class RecordingCatalog:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.appended: list[dict] = []

    def skills(self) -> list[dict]:
        return list(self.rows)

    def usable_skill(self, task_kind: str) -> dict | None:
        # Nothing is registered for this kind: the run has to ask for a proposal of its own.
        return None

    def append(self, **kwargs) -> None:
        self.appended.append(kwargs)


class FakeIndex:
    def __init__(self, available: bool = False) -> None:
        self.available = available

    def best(self, task):
        return None, "nothing in the index is near this task"


def make_lead(tmp: Path, *, wait_s: int, catalog_rows: list[dict] | None = None) -> Lead:
    lead = Lead.__new__(Lead)  # no run needed: the planning path reads what it is given
    lead.registry = RecordingRegistry()
    lead.log = QuietLog()
    lead.task = "put the deployment notes in one document"
    lead.skill_job = None
    lead.skill_search = None
    lead.reused_skill = None
    lead.config = SimpleNamespace(
        run_id="run-plan-0001", workspace=tmp, run_dir=tmp, plan_skill_wait_s=wait_s
    )
    lead.catalog = RecordingCatalog(catalog_rows or [])
    lead._skill_index = lambda: FakeIndex()  # type: ignore[method-assign]
    return lead


def plan_contracts() -> list[TaskContract]:
    return [
        TaskContract(
            id="u-1",
            objective="gather the notes",
            deliverable="notes.md",
            acceptance=("one page",),
            allowed_tools=(),
            out_of_scope=(),
            kind="generic",
            payload={"module": "docs"},
        ),
        TaskContract(
            id="u-2",
            objective="check the result",
            deliverable="verdict.json",
            acceptance=("a verdict",),
            allowed_tools=(),
            out_of_scope=(),
            kind="audit",
            payload={"module": "docs"},
        ),
    ]


def _skill_row(tmp: Path) -> dict:
    skill_dir = tmp / "skills" / "deployment-notes"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "# Deployment notes\nRead the notes, then write one page.\n", encoding="utf-8"
    )
    return {
        "name": "deployment-notes",
        "version": 1,
        "task_kind": "generic",
        "gate": "passed",
        "path": "skills/deployment-notes",
        "digest": "sha256:abc",
    }


def _answer(module, run_dir: Path, skill: str):
    """The container's answer: the status file is there the next time the plan looks."""
    real_state = module.state

    def fake_state(seen: Path):
        (run_dir / module.STATUS_FILE).write_text(
            json.dumps({"status": "done", "reason": "", "skill": skill}), encoding="utf-8"
        )
        return real_state(seen)

    return fake_state


class ProposalAtPlanTimeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_without_a_budget_the_plan_asks_nothing_and_goes_ahead(self) -> None:
        lead = make_lead(self.run_dir, wait_s=0)
        with mock.patch.object(skill_job, "enqueue") as enqueue:
            plan = lead._attach_skill(plan_contracts())
        enqueue.assert_not_called()
        self.assertEqual([contract.id for contract in plan], ["u-1", "u-2"])
        self.assertIsNone(lead.skill_job)
        self.assertNotIn("plan_proposal", lead.skill_search or {})

    def test_a_proposal_that_cannot_be_queued_does_not_stop_the_plan(self) -> None:
        lead = make_lead(self.run_dir, wait_s=5)
        with mock.patch.object(skill_job, "enqueue", side_effect=skill_job.SkillJobError("no ORCH_QUEUE_DIR")):
            plan = lead._attach_skill(plan_contracts())
        self.assertEqual(len(plan), 2)
        self.assertIn("ORCH_QUEUE_DIR", lead.skill_search["reason"])
        self.assertIsNone(lead.skill_job)  # nothing was queued, and the run does not pretend otherwise
        self.assertIn("could not be queued", lead.skill_search["reason"])

    def test_a_proposal_ready_in_time_is_carried_by_the_units_of_this_run(self) -> None:
        lead = make_lead(self.run_dir, wait_s=5, catalog_rows=[_skill_row(self.run_dir)])
        with mock.patch.object(skill_job, "enqueue", return_value="req-01"), mock.patch.object(
            skill_job, "state", side_effect=_answer(skill_job, self.run_dir, "deployment-notes")
        ):
            plan = lead._attach_skill(plan_contracts())

        # This plan carries an audit, so the run is an audit run: the skill is written for it and
        # the audit unit carries it, exactly as a reused skill would be. An audit brings its own
        # scanner, so it carries the path and not the procedure.
        self.assertEqual(plan[1].payload["skill_path"], "skills/deployment-notes")
        self.assertNotIn("skill_procedure", plan[1].payload)
        self.assertNotIn("skill_path", plan[0].payload)
        self.assertEqual(lead.skill_search["plan_proposal"], "ready")
        self.assertIsNone(lead.reused_skill)  # nothing was reused: it was written for this run
        self.assertEqual(lead.registry.kinds(), ["skill_queued"])
        self.assertEqual(lead.catalog.appended[0]["kind"], "skill_proposed")

    def test_the_units_of_a_plain_plan_carry_the_procedure_it_wrote(self) -> None:
        lead = make_lead(self.run_dir, wait_s=5, catalog_rows=[_skill_row(self.run_dir)])
        generic = [contract for contract in plan_contracts() if contract.kind == "generic"]
        with mock.patch.object(skill_job, "enqueue", return_value="req-04"), mock.patch.object(
            skill_job, "state", side_effect=_answer(skill_job, self.run_dir, "deployment-notes")
        ):
            plan = lead._attach_skill(generic)
        self.assertEqual(plan[0].payload["skill_path"], "skills/deployment-notes")
        self.assertIn("Read the notes", plan[0].payload["skill_procedure"])

    def test_a_proposal_not_ready_in_time_leaves_the_units_without_it(self) -> None:
        lead = make_lead(self.run_dir, wait_s=1)
        (self.run_dir / skill_job.JOB_FILE).write_text("{}", encoding="utf-8")
        with mock.patch.object(skill_job, "enqueue", return_value="req-02"):
            plan = lead._attach_skill(plan_contracts())
        self.assertEqual([contract.id for contract in plan], ["u-1", "u-2"])
        self.assertNotIn("skill_path", plan[0].payload)
        self.assertEqual(lead.skill_search["plan_proposal"], "not ready after 1s")
        self.assertIn("not ready after 1s", lead.skill_search["reason"])
        self.assertEqual(lead.catalog.appended, [])

    def test_a_proposal_that_produced_nothing_says_so(self) -> None:
        lead = make_lead(self.run_dir, wait_s=5)
        status = self.run_dir / skill_job.STATUS_FILE
        status.write_text(
            json.dumps({"status": "done", "reason": "nothing proved a procedure", "skill": ""}), encoding="utf-8"
        )
        with mock.patch.object(skill_job, "enqueue", return_value="req-03"):
            plan = lead._attach_skill(plan_contracts())
        self.assertEqual(len(plan), 2)
        self.assertIn("nothing proved a procedure", lead.skill_search["reason"])


class ReportTest(unittest.TestCase):
    def test_the_report_says_the_units_carried_the_plan_s_own_proposal(self) -> None:
        line = _skill_search_line({"queried": False, "reason": "no vector API", "plan_proposal": "ready"})
        self.assertIn("ready in time", line)

    def test_the_report_says_when_the_units_started_without_it(self) -> None:
        line = _skill_search_line({"queried": True, "plan_proposal": "not ready after 20s"})
        self.assertIn("started without it", line)

    def test_the_proposal_line_says_it_was_asked_while_planning(self) -> None:
        line = _skill_job_line({"status": "queued", "request": "req-01", "at": "plan"})
        self.assertIn("while planning", line)


if __name__ == "__main__":
    unittest.main()
