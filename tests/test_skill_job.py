"""The skill proposal runs in its own container (#195), like the memory review (#171).

What is asserted here is the part a person sees: the job exists, the outcome is recorded,
and a run that could not queue a proposal says so instead of going quiet.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from orchestra import skill_job
from orchestra.observability import _skill_job_line


class SkillJobStateTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_run_with_no_job_and_no_outcome_says_none(self) -> None:
        self.assertEqual(skill_job.state(self.run_dir)["status"], "none")

    def test_a_job_with_no_answer_is_queued_not_lost(self) -> None:
        (self.run_dir / skill_job.JOB_FILE).write_text("{}", encoding="utf-8")
        self.assertEqual(skill_job.state(self.run_dir)["status"], "queued")

    def test_the_outcome_is_what_the_status_file_says(self) -> None:
        (self.run_dir / skill_job.JOB_FILE).write_text("{}", encoding="utf-8")
        path = self.run_dir / skill_job.STATUS_FILE
        path.write_text(
            json.dumps({"status": "done", "reason": "", "skill": "static-audit"}), encoding="utf-8"
        )
        seen = skill_job.state(self.run_dir)
        self.assertEqual(seen["status"], "done")
        self.assertEqual(seen["skill"], "static-audit")

    def test_an_unreadable_outcome_is_named_rather_than_guessed(self) -> None:
        (self.run_dir / skill_job.STATUS_FILE).write_text("not json", encoding="utf-8")
        self.assertEqual(skill_job.state(self.run_dir)["status"], "unknown")


class SkillJobQueueTest(unittest.TestCase):
    def test_a_run_with_no_container_runtime_is_refused_with_a_reason(self) -> None:
        from orchestra.config import Config

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            (workspace / "runs" / "run-skill-0001").mkdir(parents=True)
            import os

            env = {
                "ORCH_WORKSPACE": str(workspace),
                "ORCH_INPUTS": str(workspace / "inputs"),
                "ORCH_RUN_ID": "run-skill-0001",
                "ORCH_PROVIDER": "mock",
            }
            previous = dict(os.environ)
            os.environ.update(env)
            os.environ.pop("ORCH_QUEUE_DIR", None)
            try:
                config = Config.from_env()
                with self.assertRaises(skill_job.SkillJobError) as caught:
                    skill_job.enqueue(config, {"task": "audit", "task_kind": "generic"})
                self.assertIn("ORCH_QUEUE_DIR", str(caught.exception))
            finally:
                os.environ.clear()
                os.environ.update(previous)


class ReportLineTest(unittest.TestCase):
    def test_the_report_says_the_proposal_is_queued(self) -> None:
        line = _skill_job_line({"status": "queued", "request": "req-01"})
        self.assertIn("Skill proposal", line)
        self.assertIn("queued", line)
        self.assertIn("req-01", line)

    def test_the_report_says_what_was_produced_or_refused(self) -> None:
        line = _skill_job_line({"status": "done", "skill": "static-audit", "reason": ""})
        self.assertIn("static-audit", line)
        refused = _skill_job_line({"status": "done", "skill": "", "reason": "no unit was accepted"})
        self.assertIn("no unit was accepted", refused)


if __name__ == "__main__":
    unittest.main()
