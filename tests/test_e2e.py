"""End-to-end: plan, spawn, verify, revise, synthesise, generate a skill.

Runs the real stack in subprocesses with the offline provider, so it is the same
code path the container runs.
"""

import json
import os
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
        exit_code = main(["run"])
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

    def test_report_command_prints_the_report(self):
        self.assertEqual(main(["run"]), 0)
        self.assertEqual(main(["report", "--run-id", "run-e2e-0001"]), 0)

    def test_isolation_check_passes_on_the_host(self):
        self.assertEqual(main(["isolation-check"]), 0)


if __name__ == "__main__":
    unittest.main()
