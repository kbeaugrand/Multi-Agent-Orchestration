"""A worker that drives a browser says what it did, and keeps the pictures (#200).

Kevin's request: every MCP browser action leaves a trace line - tool, target, allowed, how
long - and any screenshot it took is stored with the run, listed in the report and reachable
from the console. The worker writes under its own directory (it cannot write the run's); the
lead owns the run directory and moves the files there.
"""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra.agents.worker import Toolbox
from orchestra.observability import render_report
from orchestra.sandbox import open_sandbox


def _png() -> str:
    # One pixel, enough to prove the bytes survive the trip.
    return base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 16).decode()


class WorkerTraceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        (self.workspace / "runs" / "r1" / "artifacts").mkdir(parents=True)
        (root / "data").mkdir()
        self.sandbox = open_sandbox(self.workspace, root / "data", 8 * 1024 * 1024)
        self.toolbox = Toolbox(
            allowed=("inputs.read",),
            sandbox=self.sandbox,
            provider=mock.Mock(),
            unit_id="u1",
            deliverable="runs/r1/artifacts/u1.md",
            run_dir="runs/r1",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_screenshot_is_saved_and_the_step_is_written(self) -> None:
        answer = {
            "server": "playwright",
            "tool": "browser_navigate",
            "result": {"content": [{"type": "image", "mimeType": "image/png", "data": _png()}]},
            "images": [{"mime": "image/png", "data": _png()}],
            "exit_code": 0,
            "duration_s": 1.5,
        }
        self.toolbox._record_browser_step(  # noqa: SLF001 - the trace is the assertion
            "playwright", "browser_navigate", {"url": "http://pages/"}, answer
        )
        steps = (self.workspace / "runs" / "r1" / "artifacts" / "web" / "steps.jsonl").read_text()
        line = json.loads(steps.splitlines()[0])
        self.assertEqual(line["tool"], "browser_navigate")
        self.assertEqual(line["target"], "http://pages/")
        self.assertEqual(line["duration_ms"], 1500)
        self.assertEqual(len(line["images"]), 1)
        image = self.workspace / line["images"][0]
        self.assertTrue(image.is_file())
        self.assertTrue(image.read_bytes().startswith(b"\x89PNG"))

    def test_a_call_without_an_image_still_leaves_its_line(self) -> None:
        answer = {"server": "playwright", "tool": "browser_click", "result": {}, "images": [],
                  "exit_code": 0, "duration_s": 0.2}
        self.toolbox._record_browser_step(  # noqa: SLF001
            "playwright", "browser_click", {"element": "the search box"}, answer
        )
        line = json.loads(
            (self.workspace / "runs" / "r1" / "artifacts" / "web" / "steps.jsonl")
            .read_text()
            .splitlines()[0]
        )
        self.assertEqual(line["target"], "the search box")
        self.assertEqual(line["images"], [])


class ReportSectionTest(unittest.TestCase):
    def test_the_report_lists_the_actions_and_the_screenshots(self) -> None:
        report = render_report(
            run_id="r1",
            task="audit",
            status="accepted",
            plan_markdown="| unit |",
            tasks=[{"id": "u1", "status": "accepted", "attempts": 1, "deliverable": "d"}],
            verdicts=[],
            metrics={},
            skill=None,
            web={
                "steps": [
                    {"unit": "u1", "tool": "browser_navigate", "target": "http://pages/",
                     "exit_code": 0, "duration_ms": 1500, "images": ["runs/r1/web/a.png"]},
                ],
                "images": ["runs/r1/web/a.png"],
            },
        )
        self.assertIn("## Browser", report)
        self.assertIn("browser_navigate", report)
        self.assertIn("http://pages/", report)
        self.assertIn("`runs/r1/web/a.png`", report)

    def test_a_run_that_never_opened_a_browser_has_no_section(self) -> None:
        report = render_report(
            run_id="r1", task="audit", status="accepted", plan_markdown="| unit |",
            tasks=[], verdicts=[], metrics={}, skill=None, web={"steps": [], "images": []},
        )
        self.assertNotIn("## Browser", report)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
