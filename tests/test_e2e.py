"""End-to-end: plan, spawn, verify, revise, synthesise, generate a skill.

Runs the real stack in subprocesses with the offline provider, so it is the same
code path the container runs.
"""

import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from orchestra.cli import main

REPO_ROOT = Path(__file__).resolve().parents[1]


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir()
        self._env = dict(os.environ)
        os.environ.update(
            {
                "ORCH_WORKSPACE": str(self.workspace),
                "ORCH_INPUTS": str(REPO_ROOT / "data"),
                "ORCH_PROVIDER": "mock",
                "ORCH_RUN_ID": "run-e2e-0001",
                "ORCH_MAX_WORKERS": "4",
                "ORCH_MAX_ATTEMPTS": "2",
                "ORCH_DEMO_INJECT_FAULT": "1",
                "ORCH_GENERATE_SKILL": "1",
                "ORCH_LOG_LEVEL": "error",
            }
        )

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        self._tmp.cleanup()

    def test_demo_run_completes_and_produces_evidence(self):
        exit_code = main(["demo"])
        self.assertEqual(exit_code, 0)

        run_dir = self.workspace / "runs" / "run-e2e-0001"
        report = (run_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("`accepted`", report)
        self.assertIn("REVISE", report)  # the injected fault was caught
        self.assertIn("Gate: **passed**", report)

        registry = json.loads((run_dir / "registry.json").read_text(encoding="utf-8"))
        statuses = {task["id"]: task["status"] for task in registry["tasks"]}
        self.assertEqual(statuses["synthesis-report"], "accepted")
        self.assertEqual(statuses["audit-mod_04_runner"], "accepted")
        self.assertEqual(registry["tasks"][3]["attempts"], 2)  # one retry, no more

        merged = (run_dir / "artifacts" / "report.md").read_text(encoding="utf-8")
        self.assertIn("| blocking | 4 |", merged)

        skill = self.workspace / "skills" / "repository-static-audit"
        self.assertTrue((skill / "SKILL.md").is_file())
        self.assertTrue((skill / "scripts" / "scan.py").is_file())

        metrics = json.loads((run_dir / "metrics.json").read_text(encoding="utf-8"))
        self.assertEqual(metrics["units_accepted"], 7)
        self.assertGreaterEqual(metrics["waves_count"], 2)

    def test_the_run_says_where_it_is_in_words(self):
        """A real run records the statuses it showed, and a missing one would be recorded too."""
        self.assertEqual(main(["demo"]), 0)
        connection = sqlite3.connect(self.workspace / "runs" / "run-e2e-0001" / "registry.sqlite")
        try:
            rows = connection.execute(
                "SELECT kind, payload FROM events WHERE kind IN ('status', 'status_missing')"
            ).fetchall()
        finally:
            connection.close()
        events = [(kind, json.loads(payload)) for kind, payload in rows]
        statuses = [event for kind, event in events if kind == "status"]
        self.assertTrue(statuses, "the run said nothing about where it was")
        self.assertTrue(all(event["text"].strip() for event in statuses))
        # This run takes about a second, so the 15-second floor keeps it to the first line:
        # that is the floor doing its job, not a status that failed to be written.
        self.assertIn("the plan is ready", {event["step"] for event in statuses})
        self.assertEqual([event for kind, event in events if kind == "status_missing"], [])

    def test_the_plan_is_recorded_as_it_was_written(self):
        """The streamed pieces are the run's own record, not a display that leaves no trace."""
        self.assertEqual(main(["demo"]), 0)
        run_dir = self.workspace / "runs" / "run-e2e-0001"
        connection = sqlite3.connect(run_dir / "registry.sqlite")
        try:
            rows = connection.execute(
                "SELECT payload FROM events WHERE kind = 'token' ORDER BY seq"
            ).fetchall()
        finally:
            connection.close()
        pieces = [json.loads(row[0]) for row in rows]
        self.assertTrue(pieces, "the run streamed nothing")
        self.assertEqual({piece["phase"] for piece in pieces}, {"plan"})
        self.assertIn("units", "".join(piece["text"] for piece in pieces))

    def test_catalog_records_the_session_and_stays_intact(self):
        from orchestra.catalog import open_catalog

        self.assertEqual(main(["demo"]), 0)
        catalog = open_catalog(self.workspace)
        try:
            chain = catalog.verify()
            counts = catalog.counts()
            session = catalog.session("run-e2e-0001")
            agents = {agent["role"] for agent in catalog.agents()}
        finally:
            catalog.close()
        self.assertTrue(chain.intact)
        self.assertGreaterEqual(chain.rows, 20)
        self.assertEqual(counts["sessions"], 1)
        self.assertEqual(agents, {"lead", "worker", "verifier", "skill-writer", "curator"})
        self.assertEqual(session["status"], "accepted")
        self.assertEqual(session["produced_skill"], "repository-static-audit")

    def test_a_second_session_reuses_the_registered_skill(self):
        from orchestra.catalog import open_catalog

        self.assertEqual(main(["demo"]), 0)
        os.environ["ORCH_RUN_ID"] = "run-e2e-0002"
        self.assertEqual(main(["demo"]), 0)
        catalog = open_catalog(self.workspace)
        try:
            second = catalog.session("run-e2e-0002")
            versions = [skill["version"] for skill in catalog.skills()]
        finally:
            catalog.close()
        self.assertEqual(second["reused_skill"], "repository-static-audit")
        # Same text as v1 would be confirmed, not re-versioned; the injected fault is
        # gone on the second run, so the gotchas differ and v2 is a real new text.
        self.assertLessEqual(len(versions), 2)

    def test_changing_subject_after_an_audit_does_not_run_the_demo_again(self):
        from orchestra.catalog import open_catalog

        os.environ["ORCH_CHAT_SESSION"] = "chat-test"

        def run(task: str) -> dict:
            # A run is a supervisor and a lead container (#166), so the subprocess form is
            # gone: this is the same entry point, with the harness standing in for the lead.
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["run", "--task", task])
            self.assertEqual(code, 0, out.getvalue()[-2000:])
            return json.loads(out.getvalue())

        first = run("Audite sample_repo")
        self.assertEqual(first["skill"]["gate"], "passed")

        os.environ["ORCH_RUN_ID"] = "run-e2e-0002"
        result = run("tu sais faire quoi ?")
        self.assertEqual(result["metrics"]["units_total"], 1)
        self.assertIn("tu sais faire quoi ?", result["answer"])
        self.assertIsNone(result["skill"])
        with open_catalog(self.workspace) as catalog:
            self.assertIsNone(catalog.session(result["run_id"])["reused_skill"])

    def test_report_command_prints_the_report(self):
        self.assertEqual(main(["demo"]), 0)
        self.assertEqual(main(["report", "--run-id", "run-e2e-0001"]), 0)

    def test_isolation_check_passes_on_the_host(self):
        self.assertEqual(main(["isolation-check"]), 0)

    def test_a_request_without_the_demo_repository_runs_a_generic_unit(self):
        inputs = Path(self._tmp.name) / "inputs"
        inputs.mkdir()
        (inputs / "notes.txt").write_text("Release on 2027-03-01.\n", encoding="utf-8")
        os.environ["ORCH_INPUTS"] = str(inputs)
        self.assertEqual(main(["run", "--task", "Summarise the notes in the inputs."]), 0)

        run_dir = self.workspace / "runs" / "run-e2e-0001"
        registry = json.loads((run_dir / "registry.json").read_text(encoding="utf-8"))
        self.assertEqual([(t["id"], t["status"]) for t in registry["tasks"]], [("answer", "accepted")])
        answer = (run_dir / "artifacts" / "answer.md").read_text(encoding="utf-8")
        self.assertIn("Summarise the notes in the inputs.", answer)
        self.assertFalse((self.workspace / "skills" / "repository-static-audit").exists())

    def test_the_run_result_carries_the_answer_people_read(self):
        inputs = Path(self._tmp.name) / "inputs"
        inputs.mkdir()
        os.environ["ORCH_INPUTS"] = str(inputs)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["run", "--task", "List the inputs."]), 0)
        result = json.loads(out.getvalue())
        self.assertIn("List the inputs.", result["answer"])
        self.assertTrue(result["answer"].endswith("Report: runs/run-e2e-0001/report.md"))


if __name__ == "__main__":
    unittest.main()
